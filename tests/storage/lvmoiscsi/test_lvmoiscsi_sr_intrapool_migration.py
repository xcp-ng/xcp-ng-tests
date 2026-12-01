import pytest

from lib.host import Host
from lib.sr import SR
from lib.vdi import ImageFormat
from lib.vm import VM
from tests.storage import cold_migration_then_come_back, live_storage_migration_then_come_back

# Requirements:
# From --hosts parameter:
# - host(A1): first XCP-ng host >= 8.2 with a valid lvmoiscsi config.
# - hostA2: Second member of the pool. Can have any local SR. No need to specify it on CLI.
# From --vm parameter
# - A VM to import to the LVM SR

@pytest.mark.small_vm # run with a small VM to test the features
@pytest.mark.big_vm # and ideally with a big VM to test it scales
@pytest.mark.thick_provisioned
class Test:
    @pytest.mark.xfail_on_xcpng_9_0("TBD multipath maps are not named by SCSI id")
    def test_live_intrapool_shared_migration(self, host: Host, hostA2: Host, vm_on_lvmoiscsi_sr: VM,
                                             image_format: ImageFormat) -> None:
        sr = vm_on_lvmoiscsi_sr.get_sr()
        live_storage_migration_then_come_back(vm_on_lvmoiscsi_sr, host, hostA2, sr, image_format)

    @pytest.mark.xfail_on_xcpng_9_0("TBD XFS SR creation fails with an LVM error for the destination SR")
    def test_cold_intrapool_migration(self, host: Host, hostA2: Host, vm_on_lvmoiscsi_sr: VM, xfs_sr_on_hostA2: SR,
                                      image_format: ImageFormat) -> None:
        cold_migration_then_come_back(vm_on_lvmoiscsi_sr, host, hostA2, xfs_sr_on_hostA2, image_format)

    @pytest.mark.xfail_on_xcpng_9_0("TBD XFS SR creation fails with an LVM error for the destination SR")
    def test_live_intrapool_migration(self, host: Host, hostA2: Host, vm_on_lvmoiscsi_sr: VM, xfs_sr_on_hostA2: SR,
                                      image_format: ImageFormat) -> None:
        live_storage_migration_then_come_back(vm_on_lvmoiscsi_sr, host, hostA2, xfs_sr_on_hostA2, image_format)
