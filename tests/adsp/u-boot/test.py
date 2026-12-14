import logging

import pytest

logger = logging.getLogger(__name__)


@pytest.mark.uboot
@pytest.mark.state("uboot")
def test_uboot_version(context, adsp):
    adsp.console.sendline("version")
    adsp.console.expect("U-Boot", timeout=30)
    adsp.console.expect(adsp.uboot.prompt, timeout=30)
    logger.info("U-Boot prompt verified")
