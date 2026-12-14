"""
To ensure the tests scope is to test a feature, the ``LabgridClient`` class
handles acquisition, authentication and lifespan. It picks a free place that
matches the ``needs`` of the test, acquires it, configures SSH, and releases.
"""


import logging
import re
import subprocess
from argparse import Namespace
from contextlib import contextmanager
from os import environ
from pathlib import PurePosixPath
from time import monotonic, sleep
from urllib.parse import urlsplit

import pytest
from labgrid.driver.exception import ExecutionError
from labgrid.exceptions import NoResourceFoundError
from labgrid.remote.client import ServerError, UserError, start_session
from labgrid.resource.common import NetworkResource
from labgrid.util.helper import processwrapper
from labgrid.util.managedfile import ManagedFile
from labgrid.util.ssh import sshmanager

from hw_tests.github import GitHub
from hw_tests.opkssh import OPKSSH
from hw_tests.ssh_config import SSHConfig

logger = logging.getLogger(__name__)


class LabError(pytest.skip.Exception):
    """The lab could not run the test, for example because no place is usable.

    Raising it skips the test.
    """


class LabgridClient:
    """Select a labgrid place for a test and acquire it.

    The coordinator is ``labgrid_coordinator`` from the context or
    ``LG_COORDINATOR``. The place is selected on creation: the first free
    place, by name, whose tags include all ``needs`` from the context and
    whose resources are all available. If ``labgrid_target`` is set, only that
    place is considered. If all usable places are acquired, waits up to one
    hour. If no place is usable, or none becomes free, skips the test with
    ``LabError``.

    In GitHub Actions, the labgrid user is set to
    ``labgrid-client-<run id>-<attempt>-<job check run id>``, so jobs that run
    at the same time get different users, and places left acquired by a
    previous attempt of the same run can be taken over.

    :param context: Test context.
    """

    def __init__(self, context):
        self.context = context
        self._configure_identity()
        self.coordinator = self._resolve_coordinator()
        self._select_place()

        self.hosts = set()
        self.ssh_config = SSHConfig()
        self._opkssh = None

    def _configure_identity(self):
        self._workflow_owner = None
        if "GITHUB_RUN_ID" not in environ:
            return

        self._run_id = environ["GITHUB_RUN_ID"]
        self._run_attempt = int(environ.get("GITHUB_RUN_ATTEMPT", "1"))
        owner = (
            f"labgrid-client-{self._run_id}-{self._run_attempt}-"
            f"{environ['JOB_CHECK_RUN_ID']}"
        )
        if environ.get("LG_USERNAME", owner) != owner:
            return

        self._workflow_owner = owner
        environ["LG_USERNAME"] = owner

    def _is_previous_workflow_owner(self, acquired):
        if self._workflow_owner is None or not acquired:
            return False

        acquired_user = acquired.rsplit("/", maxsplit=1)[-1]
        match = re.fullmatch(
            rf"labgrid-client-{self._run_id}-(\d+)-\d+", acquired_user
        )
        return match is not None and int(match.group(1)) < self._run_attempt

    def _select_place(self):
        self.place = self._resolve_place()
        GitHub.mask(self.place)
        logger.info("Labgrid place: %s", self.place)

    def _resolve_coordinator(self):
        coordinator = self.context.get("labgrid_coordinator") or environ.get(
            "LG_COORDINATOR"
        )
        assert coordinator, (
            "missing labgrid_coordinator in context or LG_COORDINATOR in environment"
        )
        GitHub.mask(coordinator)
        coordinator_host = urlsplit(f"//{coordinator}").hostname
        if coordinator_host:
            GitHub.mask(coordinator_host)
        return coordinator

    def _resolve_place(self):
        needs = self.context.get("needs")
        assert needs, "missing needs in test config"
        requested = self.context.get("labgrid_target")
        selection = f"needs {needs}"
        if requested:
            selection += " and the requested labgrid_target"

        # Wait for a place that matches the needs and is not acquired by another user for 1 hour
        deadline = monotonic() + 60 * 60
        while True:
            session = start_session(self.coordinator)
            try:
                owner = f"{session.gethostname()}/{session.getuser()}"
                matches = []
                usable = []
                for place in session.places.values():
                    if requested and place.name != requested:
                        continue
                    if requested:
                        logger.debug("Explicit labgrid target found: %s", requested)
                    tags = set(place.tags)
                    tags.update(str(value) for value in place.tags.values())
                    if not (
                        all(need in tags for need in needs)
                        and place.get_remote_place_config()
                    ):
                        continue

                    matches.append(place)
                    if _place_usable(session, place):
                        usable.append(place)

                if not matches:
                    raise LabError(f"No labgrid place matches {selection}.")
                if not usable:
                    raise LabError(
                        f"{len(matches)} labgrid place(s) match {selection}, but each misses "
                        "a resource or has one that is not available. See "
                        "labgrid-client -p <place> show."
                    )
                candidates = [
                    place
                    for place in usable
                    if place.acquired in (None, owner)
                    or self._is_previous_workflow_owner(place.acquired)
                ]
                if candidates:
                    return min(candidates, key=lambda place: place.name).name

                if monotonic() >= deadline:
                    raise LabError(
                        f"No labgrid place for {selection} became free within 1 hour, "
                        f"{len(usable)} usable place(s) stayed acquired."
                    )

                logger.info(
                    "Waiting for labgrid place with needs %s; all usable places are acquired",
                    needs,
                )
            finally:
                try:
                    session.loop.run_until_complete(session.stop())
                finally:
                    session.loop.run_until_complete(session.close())
            # Check for available place every 30 seconds
            sleep(30)

    def _configure_ssh(self, session, place, target):
        resources = session.get_target_resources(place)
        for resource in resources.values():
            host = resource.params.get("host")
            if host is None:
                continue

            host = str(host).split("%", maxsplit=1)[0]
            if "://" not in host:
                self.hosts.add(host)

        # NetworkService is normally supplied by the coordinator-side place
        # config. Include it explicitly because it may be the only resource
        # that carries the SSH address.
        try:
            networkservice = target.get_resource("NetworkService", wait_avail=False)
        except NoResourceFoundError as error:
            if error.found:
                raise RuntimeError(
                    f"multiple NetworkService resources found for place {place.name}; "
                    "the SSH driver must identify the resource to use"
                ) from error
            networkservice = None
        if networkservice is not None:
            address = str(networkservice.address)
            if "://" in address:
                raise ValueError(
                    f"NetworkService address must be an SSH host, not a URI: {address}"
                )
            self.hosts.add(address)

        for host in self.hosts:
            GitHub.mask(host)
            self.ssh_config.configure_host(host)

        self._opkssh = OPKSSH(self)

    @contextmanager
    def acquire(self):
        """Acquire the place and yield its labgrid target.

        Writes the SSH config for the exporter and target hosts and checks
        SSH access. On exit, cleans up the target and releases the place if
        it was acquired here.

        The place is selected when the client is created, so another user can
        acquire it before this client does. Then the place is selected again,
        which waits if no other place is free.
        """
        while True:
            session = start_session(
                self.coordinator,
                extra={
                    "args": Namespace(
                        allow_unmatched=False,
                        initial_state=None,
                        kick=True,
                        place=self.place,
                        state=None,
                    ),
                    "env": None,
                    "role": None,
                },
            )
            acquired = False
            lost = False
            target = None

            try:
                place = session.get_place(self.place)
                owner = f"{session.gethostname()}/{session.getuser()}"
                if place.acquired == owner:
                    session.check_matches(place)
                elif self._acquire_place(session, place, owner):
                    acquired = True
                else:
                    lost = True

                if not lost:
                    place = session.get_acquired_place(self.place)
                    target = session._get_target(place)
                    self._configure_ssh(session, place, target)
                    yield target
            finally:
                try:
                    if target is not None:
                        target.cleanup()
                finally:
                    try:
                        if acquired:
                            session.loop.run_until_complete(session.release())
                    finally:
                        try:
                            session.loop.run_until_complete(session.stop())
                        finally:
                            session.loop.run_until_complete(session.close())
                            sshmanager.close_all()

            if not lost:
                return

            logger.info("Labgrid place was acquired by another user, selecting again")
            self._select_place()

    def _acquire_place(self, session, place, owner):
        """Acquire ``place``, taking it over from an earlier attempt of the run.

        :returns: ``False`` if another user acquired the place first.
        """
        try:
            if self._is_previous_workflow_owner(place.acquired):
                session.args.acquired = place.acquired
                session.loop.run_until_complete(session.release_from())
            session.loop.run_until_complete(session.acquire())
            return True
        except (UserError, ServerError):
            session.loop.run_until_complete(session.sync_with_coordinator())
            acquired = session.get_place(place.name).acquired
            if acquired in (None, owner) or self._is_previous_workflow_owner(acquired):
                raise
            return False


def _place_usable(session, place):
    resources = [
        ((exporter, group, resource.cls, name), resource)
        for exporter, groups in session.resources.items()
        for group, named in groups.items()
        for name, resource in named.items()
    ]
    for match in place.matches:
        matched = [resource for path, resource in resources if match.ismatch(path)]
        if not matched or not all(resource.avail for resource in matched):
            return False
    return True


_START_HTTP_SERVER = (
    'nohup python3 -m http.server --bind 0.0.0.0 --directory "$1" "$2" '
    '>"$1/http.log" 2>&1 </dev/null & echo $! >"$1/http.pid"; '
    'sleep 1; kill -0 "$(cat "$1/http.pid")" || { cat "$1/http.log"; exit 1; }'
)
_STOP_HTTP_SERVER = 'kill "$(cat "$1/http.pid")" 2>/dev/null; rm -rf "$1"'
_FREE_PORT = (
    "import socket; sock = socket.socket(); sock.bind(('', 0)); "
    "print(sock.getsockname()[1])"
)


def exporter_run(resource, *command):
    """Run ``command`` on the host providing ``resource``.

    :param resource: Labgrid resource, e.g. ``openocd.interface``.
    :returns: The output, without leading and trailing whitespace.
    """
    output = processwrapper.check_wrapped_output(resource, list(command))
    return output.decode(errors="replace").strip()


def exporter_resource(target):
    """Return a resource of ``target`` that is provided by an exporter.

    :raises LookupError: ``target`` has no such resource.
    """
    for resource in target.resources:
        if isinstance(resource, NetworkResource):
            return resource
    raise LookupError("no resource provided by an exporter")


@contextmanager
def exporter_http_server(resource, files):
    """Serve files over HTTP from the host providing ``resource``.

    Transfers ``files`` with labgrid, copies them to a temporary directory on
    the host, starts ``python3 -m http.server`` on a free port, and removes
    everything on exit. Files that labgrid has already transferred are not
    sent again.

    :param resource: Labgrid resource on the host, e.g. ``openocd.interface``.
    :param files: Maps paths relative to the HTTP root to local files.
    :returns: Context manager yielding ``(directory, port)``, the remote
        directory and the HTTP port.
    """
    directory = exporter_run(resource, "mktemp", "-d", "/var/tmp/hw-test-http.XXXXXX")
    assert directory.startswith("/var/tmp/hw-test-http."), f"unexpected dir: {directory}"

    try:
        remote_paths = set()
        for remote_path, source in files.items():
            remote_path = PurePosixPath(remote_path)
            if (
                remote_path.is_absolute()
                or not remote_path.parts
                or ".." in remote_path.parts
            ):
                raise ValueError(
                    f"HTTP path must be relative and stay below the server root: "
                    f"{remote_path}"
                )
            if remote_path in remote_paths:
                raise ValueError(f"duplicate HTTP path: {remote_path}")
            remote_paths.add(remote_path)

            managed = ManagedFile(str(source), resource)
            managed.sync_to_resource()
            remote_file = PurePosixPath(directory) / remote_path
            if remote_file.parent != PurePosixPath(directory):
                exporter_run(resource, "mkdir", "-p", str(remote_file.parent))
            exporter_run(resource, "cp", managed.get_remote_path(), str(remote_file))

        port = exporter_run(resource, "python3", "-c", _FREE_PORT)
        assert port.isdigit(), f"unexpected HTTP port: {port}"

        exporter_run(resource, "sh", "-c", _START_HTTP_SERVER, "sh", directory, port)
        yield directory, port
    finally:
        try:
            exporter_run(resource, "sh", "-c", _STOP_HTTP_SERVER, "sh", directory)
        except (subprocess.CalledProcessError, ExecutionError) as error:
            logger.warning("could not clean up %s: %s", directory, error)
