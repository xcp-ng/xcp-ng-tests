import pytest

from lib.host import Host
from lib.sr import SR
from lib.vdi import ImageFormat
from lib.vm import VM
from tests.storage import cold_migration_then_come_back, live_storage_migration_then_come_back

# Requirements:
# From --hosts parameter:
# - host(A1): first XCP-ng host >= 8.2 with a valid lvmoiscsi config.
# - hostB1: Master of a second pool. Any local SR.
# From --vm parameter
# - A VM to import to the LVM SR

@pytest.mark.small_vm # run with a small VM to test the features
@pytest.mark.big_vm # and ideally with a big VM to test it scales
@pytest.mark.thick_provisioned
class Test:
    @pytest.mark.xfail_on_xcpng_9_0("TBD XFS SR creation fails with an LVM error for the destination SR")
    def test_cold_crosspool_migration(self, host: Host, hostB1: Host, vm_on_lvmoiscsi_sr: VM, xfs_sr_on_hostB1: SR,
                                      image_format: ImageFormat) -> None:
        cold_migration_then_come_back(vm_on_lvmoiscsi_sr, host, hostB1, xfs_sr_on_hostB1, image_format)

    @pytest.mark.xfail_on_xcpng_9_0("TBD XFS SR creation fails with an LVM error for the destination SR")
    def test_live_crosspool_migration(self, host: Host, hostB1: Host, vm_on_lvmoiscsi_sr: VM, xfs_sr_on_hostB1: SR,
                                      image_format: ImageFormat) -> None:
        live_storage_migration_then_come_back(vm_on_lvmoiscsi_sr, host, hostB1, xfs_sr_on_hostB1, image_format)
