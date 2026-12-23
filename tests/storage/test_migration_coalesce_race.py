from __future__ import annotations

import pytest

import logging
import threading

from lib.common import wait_for

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lib.common import Defer
    from lib.host import Host
    from lib.vm import VM

# Cross-pool live migration with a coalesce of the source VDI running at the same time.
#
# The snapshot of the guest is deleted delay_secs after the start of the migration, which makes the GC of
# the source SR coalesce it into the leaf VDI of the running guest (online coalesce, with `tap-ctl commit`).
# The GC then refreshes the tapdisk of the leaf with a pause and an unpause, possibly after the storage
# migration has set up the mirror (`tap-ctl unpause -2 nbd:...`).
#
# Requirements:
# - hostB1, master of a second pool; a local SR supporting qcow2 VDIs on both pools
# - a small unix VM

@pytest.mark.small_vm
@pytest.mark.unix_vm
# not later: xapi would have already listed the snapshot to migrate with the VM, and fail on it
@pytest.mark.parametrize('delay_secs', [4])
def test_cross_pool_migration_during_coalesce(hostB1: Host, imported_vm: VM, defer: Defer,
                                              delay_secs: int) -> None:
    vm = imported_vm.clone()
    defer(lambda: vm.destroy())
    vm.start()
    vm.wait_for_os_booted()

    snapshot = vm.snapshot()
    defer(lambda: snapshot.destroy() if snapshot.exists() else None)

    errors: list[Exception] = []

    def delete_snapshot() -> None:
        try:
            snapshot.destroy()
        except Exception as e:
            errors.append(e)

    timer = threading.Timer(delay_secs, delete_snapshot)
    timer.start()
    try:
        logging.info("Migrate with the snapshot deleted %s s later", delay_secs)
        vm.migrate(hostB1)
    finally:
        timer.join()
    assert not errors, f"The snapshot could not be deleted: {errors}"

    wait_for(vm.exists, "Wait for VM on new pool")
    vm.wait_for_os_booted()
