from __future__ import annotations

import pytest

import shlex

from lib.host import Host

from . import extension

@pytest.mark.no_vm
def test_host_echoes_message(host: Host) -> None:
    """The host echoes the message given with --skeleton-message."""
    output = host.ssh(f"echo {shlex.quote(extension.message)}")
    assert output == extension.message, (
        f"The host echoed {output!r} instead of {extension.message!r}"
    )
