from __future__ import annotations

import pytest

from lib.vm import VM

from .reliability import GuestToolsReliability, ToolsVM

from typing import Any

# Requirements:
# - XCP-ng >= 8.2.
#
# From --vm parameter:
# - A Windows VM with the following requirements:
#   - User "root" present and has admin privileges
#   - Xen PV tools not installed
#   - Reports its IP via serial console on boot in this format:
#     "~xcp-ng-tests~<mac>=<ip>~end~\r\n"
#     The VM should report its IP frequently since the test script acquires the VM's IP based on a timeout.
#   - Git Bash
#   - OpenSSH:
#     - Server enabled and allowed by firewall
#     - SSH key installed into %ProgramData%\ssh\administrators_authorized_keys with appropriate permissions
#     - Registry value "HKLM\SOFTWARE\OpenSSH DefaultShell" set to the full path of Git Bash's bash.exe
#
# Specific configuration:
# - ISO image of guest tools under test following the structure in data.WIN_GUEST_TOOLS_ISOS, e.g.:
#   guest-tools-win.iso
#   ├───package
#   │   ├───XenDrivers-x64.msi
#   │   └───XenClean
#   └───testsign
#       └───*.crt
# - ISO image of other guest tools following the structure in data.OTHER_GUEST_TOOLS, e.g.:
#   other-guest-tools-win.iso
#   ├───citrix-9.4.0
#   │   ├───XenBus
#   │   ├───XenIface
#   │   ├───XenNet
#   │   ├───XenVbd
#   │   ├───XenVif
#   │   └───managementagent-9.4.0-x64.msi
#   ├───xcp-ng-8.2.2.200
#   │   └───managementagentx64.msi
#   └───xcp-ng-9.0.9000
#       ├───package
#       │   └───XenDrivers-x64.msi
#       └───testsign
#           └───*.crt
#
# The tests themselves are in reliability.py, shared with test_preinstalled.py.


class TestGuestToolsWindowsNondestructive(GuestToolsReliability):
    @pytest.fixture(scope="class")
    def tools_vm(self, vm_install_test_tools_per_test_class: VM, guest_tools_iso: dict[str, Any]) -> ToolsVM:
        return ToolsVM(vm_install_test_tools_per_test_class, guest_tools_iso.get("expected_versions"))
