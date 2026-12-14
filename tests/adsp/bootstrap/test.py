import logging
import re

import pytest

from hw_tests.labgrid import LabError

logger = logging.getLogger(__name__)

INSTALL_OPTIONS = {
    # Install U-Boot to SPI flash
    "install-uboot-spi": {
        "choice": "1",
        "roles": [],
        "done": "SPI U-Boot install complete.",
        "timeout": 600,
    },
    # Buildroot kernel and root filesystem (eMMC)
    "install-kernel-emmc": {
        "choice": "2",
        "roles": ["emmc"],
        "done": "eMMC install complete.",
        "timeout": 1800,
        "linux_source": "emmc",
        "login": "login:",
    },
    # Buildroot kernel and Fedora root filesystem (eMMC)
    "install-fedora-emmc": {
        "choice": "3",
        "roles": ["emmc", "fedora"],
        "done": "Rootfs install complete.",
        "timeout": 3600,
        "linux_source": "emmc",
        "login": "Username: ",
    },
    # Buildroot kernel and root filesystem (SPI NOR)
    "install-kernel-spi": {
        "choice": "5",
        "roles": ["nor_kernel", "nor_rootfs"],
        "done": "SPI NOR kernel + rootfs install complete.",
        "timeout": 1800,
        "linux_source": "spi",
        "login": "login:",
    },
}


@pytest.fixture
def options(context):
    names = context.get("menu_options", [])
    unknown = [name for name in names if name not in INSTALL_OPTIONS]
    assert not unknown, (
        f"unknown menu_options {unknown}, expected any of {list(INSTALL_OPTIONS)}"
    )
    return {name: INSTALL_OPTIONS[name] for name in names}


@pytest.mark.bootstrap
@pytest.mark.state("linux")
def test_bootstrap(options, adsp):
    if adsp.spi_boot is None:
        raise LabError("the board slot has no spi_boot switch")
    console = adsp.console

    roles = dict.fromkeys(role for option in options.values() for role in option["roles"])
    if roles:
        _, port = adsp.serve(
            {adsp.images.artifact_path(role): adsp.images.get(role) for role in roles}
        )

    for name, option in options.items():
        logger.info("Installing %s (installer choice %s)", name, option["choice"])
        console.expect(re.escape("Choice: "), timeout=240)
        console.sendline(option["choice"])
        if option["roles"]:
            console.expect(re.escape("PC IP address: "), timeout=240)
            console.sendline(f"{adsp.http_host}:{port}")
        console.expect(re.escape(option["done"]), timeout=option["timeout"])
        logger.info(option["done"])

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

    boots = {
        option["linux_source"]: option["login"]
        for option in options.values()
        if "linux_source" in option
    }
    adsp.uboot_source = "spi"
    for i, (source, login) in enumerate(boots.items()):
        if i:
            adsp.transition("off")
        adsp.linux_source = source
        adsp.transition("linux")
        console.expect(re.escape(login), timeout=240)
        logger.info("Linux %s from %s verified", adsp.kernel_release, source)
