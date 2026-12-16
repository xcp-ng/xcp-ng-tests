import pytest

import logging

from packaging import version

# Explicitly import package-scoped fixtures (see explanation in pkgfixtures.py)
from lib.host import Host
from pkgfixtures import host_with_saved_yum_state

from typing import Generator

@pytest.fixture(scope="package")
def host_with_hvm_fep(host: Host) -> Generator[Host, None, None]:
    logging.info("Checking for HVM FEP support")
    xen_args = host.ssh('xl info xen_commandline').split()
    if 'hvm_fep' not in xen_args and 'hvm_fep=1' not in xen_args:
        pytest.fail("HVM FEP is required for some of the XTF tests")
    yield host

@pytest.fixture(scope="package")
def host_with_dynamically_disabled_ept_sp(host: Host) -> Generator[Host, None, None]:
    """
    Disable EPT superpages before running XTF.

    The XSA-304 POC will crash hosts with vulnerable hardware if EPT SP are enabled.
    """
    logging.info("Switching EPT superpages to secure")
    host.ssh('xl set-parameters ept=no-exec-sp')
    yield host
    logging.info("Switching back EPT superpages to fast")
    host.ssh('xl set-parameters ept=exec-sp')

@pytest.fixture(scope="package")
def host_with_git_and_gcc_and_py3(host_with_saved_yum_state: Host) -> Generator[Host, None, None]:
    host = host_with_saved_yum_state
    host_less_8_3 = host.xcp_version < version.parse("8.3")
    if host_less_8_3:
        # XTF needs to be run with python3
        host.yum_install(['python36'])
        host.ssh('ln -s /usr/bin/python36 /usr/bin/python3')
    host.yum_install(['git', 'gcc'])
    yield host
    if host_less_8_3:
        host.ssh('rm /usr/bin/python3')

@pytest.fixture(scope="package")
def xtf_runner(host_with_git_and_gcc_and_py3: Host) -> Generator[str, None, None]:
    host = host_with_git_and_gcc_and_py3
    logging.info("Download and build XTF")
    tmp_dir = host.ssh('mktemp -d')
    try:
        host.execute_script(f"""set -eux
cd {tmp_dir}
git clone -b vml/xtf-runner-console-race https://github.com/xcp-ng/xtf.git
cd xtf
make -j$(nproc)
""")
    except Exception:
        logging.info("Setup failed: delete temporary directory.")
        host.ssh(f'rm -rf {tmp_dir}')
        raise
    yield f"{tmp_dir}/xtf/xtf-runner"
    # teardown
    logging.info("Delete XTF")
    host.ssh(f'rm -rf {tmp_dir}')

@pytest.fixture(scope="package")
def host_with_dom0_tests(host_with_saved_yum_state: Host) -> Generator[Host, None, None]:
    host = host_with_saved_yum_state
    host.yum_install(['xen-dom0-tests'])
    yield host
