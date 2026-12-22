from __future__ import annotations

import pytest

import logging

from data import OTHER_GUEST_TOOLS, OTHER_GUEST_TOOLS_ISO, WIN_GUEST_TOOLS_ISOS
from lib.common import wait_for
from lib.host import Host
from lib.snapshot import Snapshot
from lib.sr import SR
from lib.vm import VM
from lib.windows import (
    PowerAction,
    iso_create,
    try_get_and_store_vm_ip_serial,
    vm_shutdown_without_tools,
    wait_for_vm_running_and_ssh_up_without_tools,
)
from lib.windows.guest_tools import check_vm_driver_versions, install_guest_tools
from lib.windows.other_tools import install_other_drivers

from typing import Any, Generator

@pytest.fixture(scope="module")
def running_windows_vm_without_tools(imported_vm: VM) -> VM:
    vm = imported_vm
    if not vm.is_running():
        vm.start()
    wait_for(vm.is_running, "Wait for VM running")
    # Whenever the guest changes its serial port config, xl console will drop out.
    # Retry several times to force xl console to refresh.
    wait_for(lambda: try_get_and_store_vm_ip_serial(vm, timeout=10), "Wait for VM IP", 600)
    logging.info(f"VM IP: {vm.ip}")
    wait_for(vm.is_ssh_up, "Wait for VM SSH up")
    return vm
    # no teardown


@pytest.fixture(scope="module")
def unsealed_windows_vm_and_snapshot(
    running_windows_vm_without_tools: VM
) -> Generator[tuple[VM, Snapshot], None, None]:
    """Unseal VM and get its IP, then shut it down. Cache the unsealed state in a snapshot to save time."""
    vm = running_windows_vm_without_tools
    vm_shutdown_without_tools(vm)
    snapshot = vm.snapshot()
    yield vm, snapshot
    snapshot.destroy(verify=True)


@pytest.fixture
def running_unsealed_windows_vm(unsealed_windows_vm_and_snapshot: tuple[VM, Snapshot]) -> Generator[VM, None, None]:
    vm, snapshot = unsealed_windows_vm_and_snapshot
    vm.start()
    wait_for_vm_running_and_ssh_up_without_tools(vm)
    yield vm
    snapshot.revert()


@pytest.fixture(scope="class")
def vm_install_test_tools_per_test_class(
    unsealed_windows_vm_and_snapshot: tuple[VM, Snapshot], guest_tools_iso: dict[str, Any]
) -> Generator[VM, None, None]:
    vm, snapshot = unsealed_windows_vm_and_snapshot
    vm.start()
    wait_for_vm_running_and_ssh_up_without_tools(vm)
    install_guest_tools(vm, guest_tools_iso, PowerAction.Reboot, check=False)
    check_vm_driver_versions(vm, guest_tools_iso)
    yield vm
    snapshot.revert()


@pytest.fixture
def vm_install_test_tools_no_reboot(running_unsealed_windows_vm: VM, guest_tools_iso: dict[str, Any]) -> VM:
    install_guest_tools(running_unsealed_windows_vm, guest_tools_iso, PowerAction.Nothing)
    return running_unsealed_windows_vm


@pytest.fixture(
    scope="module",
    ids=list(WIN_GUEST_TOOLS_ISOS.keys()),
    params=list(WIN_GUEST_TOOLS_ISOS.values()),
)
def guest_tools_iso(
    host: Host, request: pytest.FixtureRequest, nfs_iso_sr: SR
) -> Generator[dict[str, Any], None, None]:
    yield from iso_create(host, nfs_iso_sr, request.param)


@pytest.fixture(scope="module")
def other_tools_iso(host: Host, nfs_iso_sr: SR) -> Generator[dict[str, Any], None, None]:
    yield from iso_create(host, nfs_iso_sr, OTHER_GUEST_TOOLS_ISO)


@pytest.fixture(ids=list(OTHER_GUEST_TOOLS.keys()), params=list(OTHER_GUEST_TOOLS.values()))
def vm_install_other_drivers(
    unsealed_windows_vm_and_snapshot: tuple[VM, Snapshot],
    other_tools_iso: dict[str, Any],
    request: pytest.FixtureRequest,
) -> Generator[tuple[VM, dict[str, Any]], None, None]:
    vm, snapshot = unsealed_windows_vm_and_snapshot
    param = request.param
    install_other_drivers(vm, other_tools_iso["name"], param)
    yield vm, param
    snapshot.revert()


@pytest.fixture(scope="class")
def vm_configure_xenplus_trace_logging(vm_install_test_tools_per_test_class: VM) -> None:
    vm_install_test_tools_per_test_class.execute_powershell_script(
        r"""$ErrorActionPreference = "Stop";
$config = @'
{
    "Logging": {
        "LogLevel": {
            "Default": "Trace",
            "Microsoft.Hosting.Lifetime": "Information"
        },
        "EventLog": {
            "LogLevel": {
                "Default": "Trace"
            }
        }
    },
    "ClipboardOptions": {
        "UnsafeAllowAnySessionForTest": true
    },
    "DiskSpaceInfoOptions": {
        "ReportIntervalMinutes": 2
    }
}
'@
$configPath = 'C:\Program Files\XCP-ng\Windows PV Drivers\xenplus\appsettings.user.json';
Set-Content -Path $configPath -Value $config -Encoding UTF8;
Restart-Service -Name xenplusXN -Force;
$service = Get-Service -Name xenplusXN;
$service.WaitForStatus(
    [System.ServiceProcess.ServiceControllerStatus]::Running,
    [TimeSpan]::FromSeconds(30))"""
    )
