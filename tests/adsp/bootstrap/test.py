import logging
import re

import pytest

from hw_tests.labgrid import LabError

logger = logging.getLogger(__name__)


@pytest.mark.bootstrap
@pytest.mark.state("linux")
def test_bootstrap(context, adsp):
    """Install U-Boot to the SPI flash and Buildroot to the eMMC, then boot both."""
    if adsp.spi_boot is None:
        raise LabError("the board slot has no spi_boot switch")
    console = adsp.console

    console.expect(re.escape("Choice: "), timeout=240)
    console.sendline("1")
    console.expect(re.escape("SPI U-Boot install complete."), timeout=600)
    logger.info("SPI install complete")

    console.expect(re.escape("Choice: "), timeout=240)
    console.sendline("2")
    console.expect(re.escape("PC IP address: "), timeout=240)
    _, port = adsp.serve({adsp.images.artifact_path("emmc"): adsp.images.get("emmc")})
    console.sendline(f"{adsp.http_host}:{port}")
    console.expect(re.escape("eMMC install complete."), timeout=1800)
    logger.info("eMMC install complete")

    console.expect(re.escape("Choice: "), timeout=240)
    console.sendline("0")
    console.expect(re.escape("Waiting for switch"), timeout=120)
    adsp.spi_boot.set(True)
    adsp.target.deactivate(adsp.spi_boot)
    console.expect(re.escape("SPI boot mode detected."), timeout=30)
    console.expect(re.escape("Rebooting..."), timeout=30)
    adsp.force("uboot")

    console.sendline("version")
    console.expect("U-Boot", timeout=30)
    console.expect(adsp.uboot.prompt, timeout=30)
    logger.info("SPI U-Boot verified")

    adsp.linux_source = "emmc"
    adsp.transition("linux")
    adsp.shell.run_check("true")
    logger.info("eMMC Linux %s verified", adsp.kernel_release)
