"""Labgrid strategy and fixture for the ADSP boards.

A test requests the adsp fixture and declares the state it starts from.
The fixture downloads the images for that state, acquires a board slot,
and brings the board there:

    @pytest.mark.state("linux")
    def test_something(context, adsp):
        adsp.shell.run_check("true")

States, as in Labgrid's UBootStrategy:

    off -> uboot -> linux

off     Board powered off.
uboot   U-Boot prompt.
linux   Kernel booted, adsp.kernel_release holds its release. The console
        is left alone after the kernel banner. adsp.shell logs in on first
        use, with the ShellDriver of the place config.

Where U-Boot and Linux come from is set by two attributes, which a test
may change between transitions:

uboot_source   jtag (default): spi_boot off, power cycle, SPL and U-Boot
               over OpenOCD. spi: spi_boot on, power cycle, U-Boot from
               the SPI flash.
linux_source   http (default): kernel, device tree, and the rootfs if the
               image flavor has one, fetched over HTTP and started with
               booti. Without a rootfs, boots with adi_bootargs and no
               ramdisk. emmc: run mmcboot. spi: run spiboot, the kernel
               and rootfs from the SPI flash.

After the board rebooted by itself, adsp.force(state) records the new
state. HTTP servers started with adsp.serve() run until the end of the
test.
"""

import enum
import logging
import time
from contextlib import ExitStack
from typing import ClassVar

import attr
import pytest
from labgrid.exceptions import NoDriverFoundError
from labgrid.strategy import Strategy, StrategyError
from labgrid.strategy.common import never_retry
from serial import SerialException

from hw_tests.github import GitHub
from hw_tests.images import Images
from hw_tests.labgrid import LabError, LabgridClient, exporter_http_server

logger = logging.getLogger(__name__)

CONSOLE_RETRY_TIMEOUT = 60

LINUX_BANNER = r"Linux version (\S+)\s"


class Status(enum.Enum):
    unknown = 0
    off = 1
    uboot = 2
    linux = 3


@attr.s(eq=False)
class ADSPStrategy(Strategy):
    """Bring an ADSP board to U-Boot or Linux."""

    bindings: ClassVar[dict] = {
        "power": "PowerProtocol",
        "openocd": "OpenOCDDriver",
        "uboot": "UBootDriver",
        "spi_boot": {"DigitalOutputProtocol", None},
    }

    status = attr.ib(default=Status.unknown)
    images = attr.ib(default=None)
    uboot_source = attr.ib(
        default="jtag", validator=attr.validators.in_(("jtag", "spi"))
    )
    linux_source = attr.ib(
        default="http", validator=attr.validators.in_(("http", "emmc", "spi"))
    )

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self._servers = ExitStack()
        self.kernel_release = None

    @property
    def console(self):
        return self.uboot.console

    @property
    def shell(self):
        """The ShellDriver of the place config, logged in. Skips without one."""
        if self.status != Status.linux:
            raise StrategyError(f"no shell in state {self.status.name}")
        try:
            shell = self.target.get_driver("ShellDriver", activate=False)
        except NoDriverFoundError as error:
            raise LabError("the place config has no ShellDriver") from error
        self.target.activate(shell)
        return shell

    @property
    def http_host(self):
        """Host of the HTTP servers, as seen from the board."""
        return self.openocd.interface.host

    def serve(self, files):
        """Serve files ({HTTP path: local file}) until cleanup(), return (directory, port)."""
        return self._servers.enter_context(
            exporter_http_server(self.openocd.interface, files)
        )

    def cleanup(self):
        self._servers.close()

    @never_retry
    def transition(self, status):
        if not isinstance(status, Status):
            status = Status[status]
        if status == Status.unknown:
            raise StrategyError(f"can not transition to {status}")
        if status == self.status:
            return

        if status == Status.off:
            self.target.deactivate(self.console)
            self.target.activate(self.power)
            self.power.off()
        elif status == Status.uboot:
            self.transition(Status.off)
            if self.uboot_source == "spi":
                self._spi_uboot()
            else:
                self._jtag_uboot()
        elif status == Status.linux:
            self.transition(Status.uboot)
            if self.linux_source == "emmc":
                self.console.sendline("run mmcboot")
                self._await_linux()
            elif self.linux_source == "spi":
                self.console.sendline("run spiboot")
                self._await_linux()
            else:
                self._http_linux()
        self.status = status

    @never_retry
    def force(self, status):
        """Record a state the board reached by itself, e.g. after a reboot."""
        if not isinstance(status, Status):
            status = Status[status]
        if status == Status.unknown:
            raise StrategyError(f"can not force state {status}")
        if status == Status.uboot:
            self.target.activate(self.uboot)
        self.status = status

    def _set_spi_boot(self, value):
        if self.spi_boot is None:
            if value:
                raise LabError(
                    "uboot_source spi needs a spi_boot switch, this slot has none"
                )
            return
        self.target.activate(self.spi_boot)
        self.spi_boot.set(value)

    def _activate_console(self):
        deadline = time.monotonic() + CONSOLE_RETRY_TIMEOUT
        while True:
            try:
                self.target.activate(self.console)
                return
            except SerialException as exc:
                if time.monotonic() >= deadline:
                    raise
                logger.info("console not ready yet (%s), retrying", exc)
                time.sleep(1)

    def _spi_uboot(self):
        self._set_spi_boot(True)
        self.power.cycle()
        self._activate_console()
        self.target.activate(self.uboot)

    def _jtag_uboot(self):
        self._set_spi_boot(False)
        self.power.cycle()
        self._activate_console()

        directory, _ = self.serve(
            {"u-boot-spl": self.images.get("spl"), "u-boot": self.images.get("uboot")}
        )
        self.target.activate(self.openocd)
        try:
            self.openocd.execute([f"cd {directory}", *self.openocd.load_commands])
        finally:
            self.target.deactivate(self.openocd)

        self.console.sendline("")
        time.sleep(0.2)
        self.target.activate(self.uboot)

    def _uboot(self, cmd, success=None, timeout=30):
        self.console.sendline(cmd)
        _, before, _, _ = self.console.expect(self.uboot.prompt, timeout=timeout)
        if success and success not in before.decode(errors="replace"):
            raise LabError(f"U-Boot {cmd.split()[0]} failed, check the lab network")

    def _await_linux(self):
        _, _, match, _ = self.console.expect(
            LINUX_BANNER, timeout=self.uboot.boot_timeout
        )
        self.kernel_release = match.group(1).decode(errors="replace")
        self.target.deactivate(self.uboot)
        logger.info("Linux %s booted", self.kernel_release)

    def _http_linux(self):
        addresses = {"kernel": "${kernel_addr_r}", "dtb": "${fdt_addr_r}"}
        if self.images.has("rootfs"):
            addresses["rootfs"] = "${ramdisk_addr_r}"
        paths = {role: self.images.artifact_path(role) for role in addresses}
        _, port = self.serve({paths[role]: self.images.get(role) for role in addresses})

        self._uboot("dhcp", "DHCP client bound", timeout=120)
        self._uboot(f"setenv httpdstp {port}")
        for role, address in addresses.items():
            url = f"{self.http_host}:/{paths[role]}"
            self._uboot(f"wget {address} {url}", "Transfer Successful", timeout=180)

        if "rootfs" in addresses:
            self._uboot("run ramargs")
            ramdisk = "${ramdisk_addr_r}"
        else:
            self._uboot("setenv bootargs ${adi_bootargs}")
            ramdisk = "-"

        self.console.sendline(f"booti ${{kernel_addr_r}} {ramdisk} ${{fdt_addr_r}}")
        self._await_linux()


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "state(state): start the test with the board in this state"
    )


@pytest.fixture
def adsp(request, context):
    """Acquire an ADSP board slot and yield its ADSPStrategy."""
    marker = request.node.get_closest_marker("state")
    state = Status[marker.args[0]] if marker else None

    images = Images(context, GitHub(context))
    if state in (Status.uboot, Status.linux):
        images.get("spl")
        images.get("uboot")
    if state == Status.linux:
        images.get("kernel")
        images.get("dtb")
        if images.has("rootfs"):
            images.get("rootfs")

    with LabgridClient(context).acquire() as target:
        target.set_binding_map({"uboot": "uboot", "spi_boot": "spi_boot"})
        strategy = ADSPStrategy(target, "adsp", images=images)
        try:
            if state:
                strategy.transition(state)
            yield strategy
        finally:
            strategy.cleanup()
