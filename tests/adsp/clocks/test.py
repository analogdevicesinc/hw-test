import logging

import pytest

from hw_tests.labgrid import LabgridClient

logger = logging.getLogger(__name__)

CDU_CFG_BASE = 0x3108F000
CDU_CFG_STRIDE = 0x4
CDU_SEL_MASK = 0x6
CDU_SEL_SHIFT = 0x1
CDU_CFG_RESET_VALUE = 0x00000001

# For each ADSP SoC store the following CDU clock data:
#   num_clko: The number of CDU outputs for the SoC.
#   reserved: The reserved CDU outputs for the SoC which
#             should not be configured by the user.
#   invalid_sels: Invalid CDU input clocks which must
#                 not be selected by the user (marked "N/A").
CDU_DATA = {
    "sc598": {
        "num_clko": 15,
        "reserved": { },
        "invalid_sels": {
            0:  {1, 2, 3},  1:  {1, 2, 3},
            2:  {1},        3:  {2, 3},
            4:  {0, 2, 3},  5:  {1, 2, 3},
            6:  {2, 3},     7:  {3},
            8:  {3},        9:  {3},
            10: {3},        12: {1, 2, 3},
            14: {0, 2, 3},
        },
    },

    "sc846": {
        "num_clko": 15,
        "reserved": {2},
        "invalid_sels": {
            0:  {3},        1:  {3},
            3:  {3},        4:  {2, 3},
            5:  {1, 2, 3},  6:  {2, 3},
            7:  {2, 3},     8:  {3},
            10: {3},        12: {1, 2, 3},
            13: {2, 3},     14: {2, 3},
        },
    },

    "sc594": {
        "num_clko": 13,
        "reserved": { },
        "invalid_sels": {
            0:  {1, 2, 3},  1:  {1, 2, 3},
            2:  {1, 2, 3},  3:  {2, 3},
            4:  {2, 3},     5:  {1, 2, 3},
            6:  {2, 3},     7:  {2, 3},
            8:  {3},        9:  {3},
            10: {3},        12: {1, 2, 3},
        },
    },

    "sc589": {
        "num_clko": 10,
        "reserved": {6},
        "invalid_sels": {
            0: {2, 3},  1: {2, 3},
            2: {2, 3},  3: {2, 3},
            4: {3},
        },
    },

    "sc573": {
        "num_clko": 10,
        "reserved": {6, 8},
        "invalid_sels": {
            0: {2, 3},  1: {2, 3},
            2: {2, 3},  3: {2, 3},
        },
    },
}

def read_cdu_reg(shell, clko):
    addr = CDU_CFG_BASE + clko * CDU_CFG_STRIDE

    return int(shell.run_check(f"devmem 0x{addr:x} 32")[0], 16)

def get_cdu_sel(shell, clko):
    value = read_cdu_reg(shell, clko)

    return (value & CDU_SEL_MASK) >> CDU_SEL_SHIFT

@pytest.mark.linux
def test_clock_select(context):
    """
    Certain CDU clock inputs are invalid (normally marked "N/A")
    as such they should not be used or selected. This test checks
    each CDU_CFG[n].SEL to ensure that is not the case.
    """
    soc = next(tag for tag in context["needs"] if tag in CDU_DATA)
    cdu = CDU_DATA[soc]

    client = LabgridClient(context)

    with client.acquire() as target:
        shell = target.get_driver("ShellDriver")

        for clko in range(cdu["num_clko"]):
            if clko in cdu["reserved"]:
                continue

            sel = get_cdu_sel(shell, clko)
            invalid = cdu["invalid_sels"].get(clko, set())

            logger.info("CDU_CLKO%d: SEL=%d", clko, sel)

            assert sel not in invalid, (
                f"{soc}: CDU_CLKO{clko} has invalid SEL={sel}"
            )

@pytest.mark.linux
def test_clock_reserved(context):
    """
    Reserved CDU ouputs are used internally by the processor and must
    not be changed or configured by users. This test checks the reserved
    CDU outputs to ensure they match their power-on/reset values.
    """
    soc = next(tag for tag in context["needs"] if tag in CDU_DATA)
    cdu = CDU_DATA[soc]

    if not cdu["reserved"]:
        pytest.skip(f"{soc}: No reserved CDU outputs")

    client = LabgridClient(context)

    with client.acquire() as target:
        shell = target.get_driver("ShellDriver")

        for clko in sorted(cdu["reserved"]):
            value = read_cdu_reg(shell, clko)

            logger.info(
                "CDU_CLKO%d: REG=0x%08x RESET=0x%08x",
                clko, value, CDU_CFG_RESET_VALUE
            )

            assert value == CDU_CFG_RESET_VALUE, (
                f"{soc}: Reserved CDU_CLKO{clko} has been modified: "
                f"expected 0x{CDU_CFG_RESET_VALUE:08x}, "
                f"got 0x{value:08x}"
            )
