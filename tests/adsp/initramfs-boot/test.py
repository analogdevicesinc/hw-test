import re

import pytest


@pytest.mark.linux
@pytest.mark.state("linux")
def test_initramfs_boot(context, adsp):
    """Boot the kernel of the change to the initramfs shell, check it is the one running."""
    release = adsp.shell.run_check("uname -r")[0]
    assert release == adsp.kernel_release

    commit = context.get("repository", {}).get("linux", {}).get("ref", "")
    if re.fullmatch(r"[0-9a-f]{40}", commit):
        assert f"-g{commit[:12]}" in release
