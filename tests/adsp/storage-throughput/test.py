"""Measure the sequential throughput of the SPI NOR flash and the eMMC.

Runs on any ADSP board: a board without one of the devices skips its part.
The lower bounds come from ``[floors."<needs>"]`` in config.toml, keyed by
the needs of the run as in the test id, e.g. ``sc598+ezkit``. A board
without an entry is measured and logged only, a device with an entry must
be present.

The board boots over JTAG and HTTP into the initramfs, so neither flash is
in use. Each measured region is copied to RAM first and written back as the
write measurement, then verified against the copy. The board thus usually
keeps its flash contents, but no test may rely on that: a failure or reset
in the middle leaves the region partly written.

Timing is taken on the board from /proc/uptime (10 ms resolution), each
measurement runs REPEAT times and the median is checked against the floor.
The NOR SPI clock and bus widths and the eMMC bus mode are logged and named
in the failure message, as a slow bus setup is the usual cause of a low rate.
"""

import logging
import os
import re
import statistics

import pytest

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
REPEAT = 3

NOR_READ_SIZE = 16 * MIB
NOR_WRITE_SIZE = 2 * MIB
EMMC_SIZE = 256 * MIB
EMMC_MIN_SIZE = 32 * MIB
EMMC_BLOCK = MIB

RAM_MARGIN = 64 * MIB
SCRATCH = "/run/storage-throughput"

# Slowest plausible rates in MiB/s on any board, to size the timeouts. The
# keys are also the measurements a floor may be given for.
SLOWEST = {
    ("nor", "read"): 0.5,
    ("nor", "erase"): 0.02,
    ("nor", "write"): 0.02,
    ("emmc", "read"): 2.0,
    ("emmc", "write"): 1.0,
}

TOOLS = ("dd", "md5sum", "mount")
NOR_TOOLS = ("flash_erase",)


def _timeout(kind, op, size):
    return size / MIB / SLOWEST[(kind, op)] * 2 + 60


def _measure(shell, results, kind, op, command, size):
    """Run command on the board, add its throughput over size in MiB/s."""
    output = shell.run_check(
        "read t0 _ </proc/uptime && "
        f"{command} && "
        'read t1 _ </proc/uptime && echo "elapsed $t0 $t1"',
        timeout=_timeout(kind, op, size),
    )
    line = next(line for line in reversed(output) if line.startswith("elapsed "))
    start, end = map(float, line.split()[1:])
    results.setdefault((kind, op), (size, []))[1].append(
        size / MIB / max(end - start, 0.01)
    )


def _md5(shell, command, timeout=120):
    """md5 of the output of command."""
    return shell.run_check(f"{command} | md5sum", timeout=timeout)[-1].split()[0]


def _nor_device(shell):
    """The largest NOR MTD device, as (name, size, erasesize), or None."""
    devices = []
    for line in shell.run_check("cat /proc/mtd"):
        match = re.match(r"(mtd\d+): ([0-9a-f]+) ([0-9a-f]+) ", line)
        if not match:
            continue
        name = match.group(1)
        if shell.run_check(f"cat /sys/class/mtd/{name}/type")[0] == "nor":
            devices.append((int(match.group(2), 16), name, int(match.group(3), 16)))
    if not devices:
        return None
    size, name, erasesize = max(devices)
    return name, size, erasesize


def _emmc_device(shell):
    """The eMMC user area, as (name, size), or None."""
    output = shell.run_check(
        "for d in /sys/block/mmcblk*; do "
        '[ -e "$d/device/type" ] && '
        'echo "${d##*/} $(cat $d/device/type) $(cat $d/size)"; '
        "done; true"
    )
    for line in output:
        fields = line.split()
        if (
            len(fields) == 3
            and re.fullmatch(r"mmcblk\d+", fields[0])
            and fields[1] == "MMC"
        ):
            return fields[0], int(fields[2]) * 512
    return None


def _first(shell, command):
    """First output line of a command, or "?" if it fails or prints nothing."""
    output, _, code = shell.run(command, decodeerrors="replace")
    return output[0].strip() if code == 0 and output and output[0].strip() else "?"


def _of_u32(shell, path):
    """A device tree cell, or None if the property is missing."""
    output, _, code = shell.run(f"od -An -tx1 {path}")
    if code != 0:
        return None
    data = "".join("".join(output).split())
    return int(data[:8], 16) if len(data) >= 8 else None


def _nor_setup(shell, name):
    """JEDEC ID, SPI clock, and bus widths of the SPI NOR, from sysfs and the DT.

    The SPI device is the first parent of the MTD device with a spi-nor
    directory, as a board may have several flashes. The read protocol the
    driver chose is only in debugfs, which the debug kernel lacks, so the
    widths are those the device tree allows.
    """
    device = _first(
        shell,
        f"d=$(readlink -f /sys/class/mtd/{name}/device); "
        'while [ -n "$d" ] && [ ! -d "$d/spi-nor" ]; do d=${d%/*}; done; echo "$d"',
    )
    if device == "?":
        return "spi-nor device not found"
    jedec = _first(shell, f"cat {device}/spi-nor/jedec_id")
    hz = _of_u32(shell, f"{device}/of_node/spi-max-frequency")
    rx = _of_u32(shell, f"{device}/of_node/spi-rx-bus-width") or 1
    tx = _of_u32(shell, f"{device}/of_node/spi-tx-bus-width") or 1
    mhz = f"{hz / 1e6:g} MHz" if hz else "? MHz"
    return f"jedec {jedec}, {mhz}, rx x{rx} tx x{tx}"


def _emmc_setup(shell, name):
    """Card, bus mode, bus width, and clock limit of the eMMC, from dmesg and the DT."""
    card = _first(shell, f"cat /sys/block/{name}/device/name")
    mode = _first(
        shell, "dmesg | sed -n 's/.*: new \\(.*\\) MMC card at.*/\\1/p' | tail -1"
    )
    host = f'"$(readlink -f /sys/block/{name}/device/..)/device/of_node"'
    width = _of_u32(shell, f"{host}/bus-width")
    hz = _of_u32(shell, f"{host}/max-frequency")
    mhz = f"max {hz / 1e6:g} MHz" if hz else "max ? MHz"
    return f"{card}, {mode}, {width or '?'} bits, {mhz}"


def _available_ram(shell):
    for line in shell.run_check("cat /proc/meminfo"):
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise AssertionError("no MemAvailable in /proc/meminfo")


def _restore(shell, commands, timeout):
    """Write a copy back after a failure, without hiding the failure."""
    try:
        for command in commands:
            shell.run_check(command, timeout=timeout)
    except Exception:
        logger.exception("restore failed, the flash region is left partly written")


def _nor(shell, results, name, size, erasesize):
    device = f"/dev/{name}"
    read_count = max(1, min(NOR_READ_SIZE, size) // erasesize)
    write_count = max(1, min(NOR_WRITE_SIZE, size) // erasesize)
    read_size = read_count * erasesize
    write_size = write_count * erasesize
    copy = f"{SCRATCH}/nor.bin"
    dd = f"bs={erasesize} count={write_count}"
    erase = f"flash_erase -q {device} 0 {write_count}"
    write = f"dd if={copy} of={device} {dd}"

    shell.run_check(
        f"dd if={device} of={copy} {dd}", timeout=_timeout("nor", "read", write_size)
    )
    reference = _md5(shell, f"cat {copy}")

    read = f"dd if={device} of=/dev/null bs={erasesize} count={read_count}"
    for _ in range(REPEAT):
        _measure(shell, results, "nor", "read", read, read_size)

    try:
        for _ in range(REPEAT):
            _measure(shell, results, "nor", "erase", erase, write_size)
            _measure(shell, results, "nor", "write", write, write_size)
    except Exception:
        _restore(
            shell,
            [erase, write],
            _timeout("nor", "erase", write_size) + _timeout("nor", "write", write_size),
        )
        raise

    readback = _md5(shell, f"dd if={device} {dd} 2>/dev/null")
    assert readback == reference, f"{device} reads back other data than written"


def _emmc(shell, results, name, count):
    device = f"/dev/{name}"
    size = count * EMMC_BLOCK
    copy = f"{SCRATCH}/emmc.bin"
    dd = f"bs={EMMC_BLOCK} count={count}"
    read = f"dd if={device} of=/dev/null {dd} iflag=direct"
    write = f"dd if={copy} of={device} {dd} oflag=direct conv=fsync"
    read_timeout = _timeout("emmc", "read", size)

    shell.run_check(f"dd if={device} of={copy} {dd} iflag=direct", timeout=read_timeout)
    reference = _md5(shell, f"cat {copy}")

    for _ in range(REPEAT):
        _measure(shell, results, "emmc", "read", read, size)

    try:
        for _ in range(REPEAT):
            _measure(shell, results, "emmc", "write", write, size)
    except Exception:
        _restore(shell, [write], _timeout("emmc", "write", size))
        raise

    readback = _md5(
        shell, f"dd if={device} {dd} iflag=direct 2>/dev/null", read_timeout
    )
    assert readback == reference, f"{device} reads back other data than written"


def _summary(board, devices, rows, floors):
    """Add the results to the job summary, when run in GitHub Actions."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"### storage-throughput {board}", ""]
    if floors is None:
        lines += ["No floors for this board, measured only.", ""]
    lines += [f"{device}  " for device in devices] + [""]
    if rows:
        lines += ["| | median MiB/s | runs | floor |", "|---|---:|---|---:|"]
        for kind, op, median, rates, floor in rows:
            mark = " ❌" if floor is not None and median < floor else ""
            runs = ", ".join(f"{r:.2f}" for r in rates)
            limit = "–" if floor is None else f"{floor:g}"
            lines.append(f"| {kind} {op} | {median:.2f}{mark} | {runs} | {limit} |")
        lines.append("")
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def _floors(context):
    """Floors of the board of this run, as {kind: {op: MiB/s}}, or None."""
    board = "+".join(context.get("needs", []))
    floors = (context.get("floors") or {}).get(board)
    if floors is None:
        logger.warning("no floors for %r in config.toml, measuring only", board)
        return None
    unknown = [
        f"{kind}.{op}"
        for kind, ops in floors.items()
        for op in (ops if isinstance(ops, dict) else [""])
        if (kind, op) not in SLOWEST
    ]
    assert not unknown, f"unknown floors for {board!r}: {', '.join(unknown)}"
    return floors


@pytest.mark.linux
@pytest.mark.state("linux")
def test_storage_throughput(context, adsp, record_property):
    """Read, erase, and write throughput of the SPI NOR flash and the eMMC."""
    shell = adsp.shell
    board = "+".join(context.get("needs", []))
    board_floors = _floors(context)
    floors = board_floors or {}
    devices = []

    nor = _nor_device(shell)
    emmc = _emmc_device(shell)
    for kind, device, what in (("nor", nor, "SPI NOR"), ("emmc", emmc, "eMMC")):
        if device is None:
            assert kind not in floors, f"no {what} device, is it probed?"
            logger.info("no %s device, skipping it", what)
            devices.append(f"{what}: not present")
    if nor is None and emmc is None:
        pytest.skip("the board has neither a SPI NOR nor an eMMC")

    tools = TOOLS + (NOR_TOOLS if nor else ())
    missing = [tool for tool in tools if shell.run(f"command -v {tool}")[2] != 0]
    assert not missing, f"the rootfs lacks {', '.join(missing)}"

    setup = {}
    nor_copy = emmc_copy = 0
    if nor:
        name, size, erasesize = nor
        nor_copy = max(1, min(NOR_WRITE_SIZE, size) // erasesize) * erasesize
        setup["nor"] = _nor_setup(shell, name)
        logger.info(
            "NOR /dev/%s: %d MiB, erase block %d KiB, %s",
            name,
            size // MIB,
            erasesize // 1024,
            setup["nor"],
        )
        devices.append(f"SPI NOR /dev/{name}, {size // MIB} MiB: {setup['nor']}")

    if emmc:
        name, size = emmc
        room = _available_ram(shell) - RAM_MARGIN - nor_copy
        emmc_copy = min(EMMC_SIZE, size, room) // EMMC_BLOCK * EMMC_BLOCK
        assert emmc_copy >= EMMC_MIN_SIZE, (
            f"only {room // MIB} MiB RAM free for the eMMC copy, "
            f"need {EMMC_MIN_SIZE // MIB} MiB"
        )
        if emmc_copy < min(EMMC_SIZE, size):
            logger.warning("eMMC region cut to %d MiB to fit RAM", emmc_copy // MIB)
        setup["emmc"] = _emmc_setup(shell, name)
        logger.info("eMMC /dev/%s: %d MiB, %s", name, size // MIB, setup["emmc"])
        devices.append(f"eMMC /dev/{name}, {size // MIB} MiB: {setup['emmc']}")

    for kind, description in setup.items():
        record_property(f"{kind}_setup", description)

    scratch_size = nor_copy + emmc_copy + MIB
    shell.run_check(
        f"mkdir -p {SCRATCH} && mount -t tmpfs -o size={scratch_size} tmpfs {SCRATCH}"
    )

    results = {}
    if nor:
        _nor(shell, results, *nor)
    if emmc:
        _emmc(shell, results, emmc[0], emmc_copy // EMMC_BLOCK)

    failures = []
    rows = []
    for (kind, op), (size, rates) in results.items():
        median = statistics.median(rates)
        floor = floors.get(kind, {}).get(op)
        logger.info(
            "%-4s %-5s %8.2f MiB/s median over %d MiB (%s), floor %s",
            kind,
            op,
            median,
            size // MIB,
            ", ".join(f"{r:.2f}" for r in rates),
            floor if floor is not None else "none",
        )
        record_property(f"{kind}_{op}_mib_s", round(median, 3))
        rows.append((kind, op, median, rates, floor))
        if floor is not None and median < floor:
            failures.append(
                f"{kind} {op} {median:.2f} MiB/s < {floor} MiB/s ({setup[kind]})"
            )
    _summary(board, devices, rows, board_floors)
    assert not failures, "\n".join(failures)
