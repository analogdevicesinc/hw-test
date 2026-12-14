.. description::

   Test API and client reference for hw-test.

.. _labgrid-client-repo:

Integrate with the API
======================

A client is the test process that reserves a board slot and drives the board.
This page assumes the board is already registered. To add a new board, see
:ref:`integrate-hardware`.

For the first local run, virtualenv setup, ``LG_COORDINATOR``, and basic
``pytest`` commands, start with :ref:`run-a-test`. This page only
covers reusable client code.

For labgrid command details, use the upstream
:external+labgrid:doc:`labgrid documentation <index>`.

Useful labgrid inspection commands:

.. code:: bash

   labgrid-client places
   labgrid-client resources
   labgrid-client who
   labgrid-client -p <place> show

Use the client API
++++++++++++++++++

Tests should use ``hw_tests.labgrid.LabgridClient`` instead of open-coding
labgrid session handling. It selects a matching place from ``needs``, acquires
it, configures SSH, and releases it at the end.

Places with a missing or unavailable resource are left out. If no place is
usable, or none becomes free within one hour, the test is skipped with a
``LabError``.

Small smoke test:

.. code:: python

   from hw_tests.labgrid import LabgridClient, exporter_resource, exporter_run


   def test_smoke(context):
       client = LabgridClient(context)
       with client.acquire() as target:
           exporter_run(exporter_resource(target), "true")

U-Boot style test:

The images are resolved by role with ``Images``, so the same test runs against
Buildroot, standalone U-Boot, and Yocto builds. See
:ref:`write-a-test` for how flavor detection, ``needs``-based target selection,
and the ``tests/<category>/artifacts.toml`` descriptor work.

.. code:: python

   from hw_tests.github import GitHub
   from hw_tests.images import Images
   from hw_tests.labgrid import LabgridClient, exporter_http_server


   def test_uboot_version(context):
       images = Images(context, GitHub(context))

       spl = images.get("spl")
       uboot_image = images.get("uboot")

       client = LabgridClient(context)
       with client.acquire() as target:
           spi_boot = target.get_driver("DigitalOutputProtocol", name="spi_boot")
           power = target.get_driver("PowerProtocol")
           openocd = target.get_driver("OpenOCDDriver", activate=False)
           uboot = target.get_driver("UBootDriver", name="uboot", activate=False)

           spi_boot.set(False)
           power.cycle()

           files = {"u-boot-spl": spl, "u-boot": uboot_image}
           with exporter_http_server(openocd.interface, files) as (directory, _):
               target.activate(openocd)
               try:
                   openocd.execute([f"cd {directory}", *openocd.load_commands])
               finally:
                   target.deactivate(openocd)

           target.activate(uboot)
           uboot.console.sendline("version")
           uboot.console.expect("U-Boot", timeout=30)

``exporter_http_server`` serves the files from the hardware host of the given
resource, here the one OpenOCD runs on.

With a platform strategy, the test only declares the state it starts from and
the strategy does the boot; see :ref:`write-a-test`. With the ADSP strategy,
for example:

.. code:: python

   import pytest


   @pytest.mark.state("uboot")
   def test_uboot_version(context, adsp):
       adsp.console.sendline("version")
       adsp.console.expect("U-Boot", timeout=30)

Test configuration
++++++++++++++++++

Each test has a ``config.toml`` that contains default context values of a test
set. For example, the ``needs`` list selects compatible
:ref:`board slots <hw-test-glossary>`:

.. code:: toml

   needs = ["sc598", "ezkit"]

A test can also override the image roles of its category in
``[artifacts.<flavor>.<role>]`` tables; see :ref:`write-a-test`.

Any context value can be overridden when triggering a test; see
:ref:`run-a-test` for the local command-line form and :ref:`run-tests-in-ci`
for GitHub Actions.
