"""Run the kselftests of the kernel under test, see hw_tests.kselftest."""

import os
from pathlib import Path

import pytest

from hw_tests import kselftest
from hw_tests.labgrid import LabError

DIR = "/tmp/kselftest"

# Commands stay short, the console drops what is past ~510 bytes of a line.
WAIT_FOR_IP = (
    "i=0; until ip -4 -o addr show scope global | grep -q inet; do"
    " [ $i -ge 30 ] && exit 1; i=$((i + 1)); sleep 1; done"
)


@pytest.mark.linux
@pytest.mark.state("linux")
def test_kselftest(context, adsp):
    shell = adsp.shell
    if shell.run(WAIT_FOR_IP, timeout=60)[2]:
        raise LabError("no network in Linux to fetch the kselftest package")
    _, port = adsp.serve({"kselftest.tar.gz": adsp.images.get("kselftest")})
    shell.run_check(f"rm -rf {DIR} && mkdir -p {DIR}")
    shell.run_check(
        f"wget -q -O - http://{adsp.http_host}:{port}/kselftest.tar.gz | gunzip | tar -x -C {DIR}",
        timeout=300,
    )

    needs = context["needs"]
    kselftest.run(
        shell,
        DIR,
        context["kselftest"],
        Path(os.environ.get("HW_TEST_REPORT_DIR", "_reports")) / "kselftest" / "-".join(needs),
        " ".join(needs),
        adsp.kernel_release,
        context.get("kselftest_collections"),
    )
