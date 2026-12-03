import pytest

from hw_tests.labgrid import LabgridClient, exporter_resource, exporter_run


@pytest.mark.smoke
def test_smoke(context):
    client = LabgridClient(context)
    with client.acquire() as target:
        exporter_run(exporter_resource(target), "true")
