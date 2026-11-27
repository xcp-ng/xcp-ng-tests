from __future__ import annotations

import json
import os
import shlex

from lib.blktap import TapCtl
from lib.common import MiB, wait_for

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lib.host import Host
    from lib.vm import VM

# the NBD client of the NBD tests, copied to dom0 and run there
NBD_CLIENT_SCRIPT = os.path.join(os.path.dirname(__file__), 'nbd_client.py')

def wait_for_guest_device(vm: VM, device: str, present: bool = True) -> None:
    """Wait for /dev/<device> to appear in the guest (or to disappear, if present is False)."""
    wait_for(lambda: (vm.ssh_with_result(f'test -b /dev/{device}').returncode == 0) == present,
             f"Wait for /dev/{device} to {'appear in' if present else 'disappear from'} the guest",
             timeout_secs=30)

def write_then_read(vm: VM, device: str, size_mib: int) -> None:
    """Write random data to the device, then read it back through tapdisk."""
    vm.ssh(f'dd if=/dev/urandom of=/dev/{device} bs=1M count={size_mib} conv=fsync status=none')
    # drop the guest page cache, so that the read goes through tapdisk
    vm.ssh(f'blockdev --flushbufs /dev/{device}')
    vm.ssh(f'dd if=/dev/{device} of=/dev/null bs=1M count={size_mib} status=none')

def assert_tapdisk_io(host: Host, pid: int, minor: int, size_mib: int) -> None:
    """Check that tapdisk served at least size_mib MiB of reads and of writes."""
    read_secs, written_secs = TapCtl(host).stats(pid, minor)['secs']  # in 512-byte sectors
    expected = size_mib * MiB // 512
    assert written_secs >= expected, \
        f"tapdisk wrote {written_secs} sectors, expected at least {expected}"
    assert read_secs >= expected, \
        f"tapdisk read {read_secs} sectors, expected at least {expected}"

def write_concurrently(vm: VM, devices: list[str], size_mib: int) -> None:
    """Write random data to all the devices at the same time, fail if any write fails."""
    # a bare `wait` always succeeds: wait for each pid to get its exit status
    writes = ' '.join(
        f'dd if=/dev/urandom of=/dev/{device} bs=1M count={size_mib} conv=fsync status=none & pids="$pids $!";'
        for device in devices
    )
    vm.ssh(f'pids=; {writes} for pid in $pids; do wait $pid || exit 1; done')

def assert_tapdisk_destroyed(host: Host, pid: int, minor: int) -> None:
    """Check that neither the tapdisk process nor its minor are still listed by tap-ctl."""
    for option, value in (('-p', pid), ('-m', minor)):
        result = host.ssh_with_result(f'tap-ctl list {option} {value}')
        assert result.returncode != 0 or not result.stdout.strip(), \
            f"tap-ctl list {option} {value} still lists a tapdisk:\n{result.stdout}"

def wait_for_tapdisk_exit(host: Host, pid: int) -> None:
    # The driver refuses to free a minor (EBUSY) as long as its ring is in use (ring->task
    # in drivers/block/blktap2/ring.c), which lasts until the tapdisk exits, even after
    # the detach: the minors can only be freed once the tapdisk exited, after its last detach.
    wait_for(lambda: host.ssh_with_result(f'test -d /proc/{pid}').returncode != 0,
             f"Wait for tapdisk {pid} to exit after its last detach", timeout_secs=30)

def nbd_client_result(output: str) -> dict[str, Any]:
    """What the NBD client observed: the JSON object on its last output line."""
    try:
        return json.loads(output.splitlines()[-1])
    except (IndexError, ValueError):
        raise AssertionError(f"the NBD client failed:\n{output}") from None

class NbdClientProcess:
    """A command of the NBD client running in the background in dom0."""

    def __init__(self, host: Host, pid: int, output_path: str) -> None:
        self.host = host
        self.pid = pid
        self.output_path = output_path

    def running(self) -> bool:
        return self.host.ssh_with_result(f'test -d /proc/{self.pid}').returncode == 0

    def wait(self) -> dict[str, Any]:
        wait_for(lambda: not self.running(),
                 f"Wait for the NBD client {self.pid} to finish", timeout_secs=60, retry_delay_secs=1)
        return nbd_client_result(self.host.ssh(f'cat {self.output_path}'))

    def cleanup(self) -> None:
        self.host.ssh(f'kill {self.pid}', check=False)
        self.host.ssh(f'rm -f {self.output_path}')

class NbdClient:
    """The NBD client of nbd_client.py, run in dom0 on the NBD server of a tapdisk."""

    def __init__(self, host: Host, script: str, pid: int, minor: int) -> None:
        self.host = host
        self.script = script
        self.pid = pid
        self.minor = minor
        self.socket = f'/var/run/blktap-control/nbd{pid}.{minor}'
        self.processes: list[NbdClientProcess] = []

    def _command(self, command: str, options: dict[str, str | int | float]) -> str:
        args = ['python3', self.script, command,
                '--socket', self.socket, '--pid', str(self.pid), '--minor', str(self.minor)]
        for name, value in options.items():
            args += [f"--{name.replace('_', '-')}", str(value)]
        return shlex.join(args)

    def run(self, command: str, **options: str | int | float) -> dict[str, Any]:
        """Run a command of the client, return what it observed."""
        return nbd_client_result(self.host.ssh(self._command(command, options)))

    def start(self, command: str, **options: str | int | float) -> NbdClientProcess:
        """Run a command of the client in the background."""
        output_path = self.host.ssh('mktemp /tmp/nbd-client-XXXXXX.out')
        pid = self.host.ssh(f'setsid {self._command(command, options)} > {output_path} 2>&1 < /dev/null & echo $!')
        process = NbdClientProcess(self.host, int(pid), output_path)
        self.processes.append(process)
        return process

    def cleanup(self) -> None:
        for process in self.processes:
            process.cleanup()
