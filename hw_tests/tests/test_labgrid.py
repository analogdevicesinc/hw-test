from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

import attr
import pytest
from labgrid import Target
from labgrid.exceptions import NoResourceFoundError
from labgrid.remote.client import ServerError
from labgrid.remote.common import ResourceMatch
from labgrid.resource.common import Resource

from hw_tests.labgrid import (
    LabError,
    LabgridClient,
    exporter_http_server,
    exporter_resource,
)


@attr.s(eq=False)
class LocalResource(Resource):
    """Resource on this host, so commands and transfers run locally."""

    avail = attr.ib(default=True)


@pytest.fixture
def resource(target):
    return LocalResource(target, name=None)


@pytest.fixture
def target():
    return Target("test")


def _get(port, path):
    with urlopen(f"http://127.0.0.1:{port}/{path}", timeout=10) as response:
        return response.read()


def test_exporter_http_server_serves_files_at_requested_paths(resource, tmp_path):
    kernel = tmp_path / "Image"
    emmc = tmp_path / "emmc.img.gz"
    kernel.write_bytes(b"kernel")
    emmc.write_bytes(b"emmc")

    with exporter_http_server(
        resource,
        {kernel.name: kernel, "debug/emmc.img.gz": emmc},
    ) as (directory, port):
        assert directory.startswith("/var/tmp/hw-test-http.")
        assert _get(port, "Image") == b"kernel"
        assert _get(port, "debug/emmc.img.gz") == b"emmc"
        assert not (Path(directory) / "Image").is_symlink()

    assert not Path(directory).exists()


@pytest.mark.parametrize("remote_path", ["", "/outside", "../outside", "a/../../outside"])
def test_exporter_http_server_rejects_paths_outside_root(resource, remote_path):
    with pytest.raises(
        ValueError, match="below the server root"
    ), exporter_http_server(resource, {remote_path: Path("emmc.img.gz")}):
        pass


def test_exporter_http_server_rejects_duplicate_normalized_paths(resource, tmp_path):
    image = tmp_path / "emmc.img.gz"
    image.write_bytes(b"emmc")

    with pytest.raises(
        ValueError, match="duplicate HTTP path"
    ), exporter_http_server(
        resource,
        {"debug/emmc.img.gz": image, "debug/./emmc.img.gz": image},
    ):
        pass


def test_concurrent_http_servers_use_isolated_roots(resource, tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.write_bytes(b"first")
    second.write_bytes(b"second")

    with (
        exporter_http_server(resource, {"u-boot": first}) as (first_dir, first_port),
        exporter_http_server(resource, {"u-boot": second}) as (second_dir, second_port),
    ):
        assert first_dir != second_dir
        assert first_port != second_port
        assert _get(first_port, "u-boot") == b"first"
        assert _get(second_port, "u-boot") == b"second"


def test_exporter_resource_needs_an_exporter(target, resource):
    with pytest.raises(LookupError):
        exporter_resource(target)


def test_labgrid_client_selects_configured_place_without_local_env_file(
    monkeypatch, tmp_path
):
    """Select a tagged place only when its coordinator config is available."""

    class FakeLoop:
        def run_until_complete(self, result):
            return result

    unconfigured_place = SimpleNamespace(
        name="MUN-00-SC598_EZKIT-01",
        tags={"board": "sc598", "kind": "ezkit"},
        acquired=None,
        matches=[],
        get_remote_place_config=dict,
    )
    place = SimpleNamespace(
        name="MUN-01-SC598_EZKIT-02",
        tags={"board": "sc598", "kind": "ezkit"},
        acquired=None,
        matches=[],
        get_remote_place_config=lambda: {"drivers": [{"SSHDriver": {"name": "ssh"}}]},
    )
    session = SimpleNamespace(
        resources={},
        places={unconfigured_place.name: unconfigured_place, place.name: place},
        loop=FakeLoop(),
        gethostname=lambda: "test-host",
        getuser=lambda: "test-user",
        stop=lambda: None,
        close=lambda: None,
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LG_COORDINATOR", "coordinator.example:20408")
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.setattr("hw_tests.labgrid.start_session", lambda coordinator: session)

    client = LabgridClient({"needs": ["sc598", "ezkit"]})

    assert client.place == place.name


def test_labgrid_client_rejects_ambiguous_networkservice(monkeypatch):
    """Do not silently ignore multiple NetworkService resources."""

    client = object.__new__(LabgridClient)
    client.hosts = set()
    client.ssh_config = SimpleNamespace(configure_host=lambda host: None)

    target = SimpleNamespace(
        get_resource=lambda resource, wait_avail: (_ for _ in ()).throw(
            NoResourceFoundError(
                "multiple NetworkService resources", found=["ssh", "dut"]
            )
        )
    )
    session = SimpleNamespace(get_target_resources=lambda place: {})
    place = SimpleNamespace(name="board")

    with pytest.raises(RuntimeError, match="multiple NetworkService"):
        client._configure_ssh(session, place, target)


def test_labgrid_client_cleans_up_target_before_release(monkeypatch):
    """Clean up Labgrid drivers before releasing the coordinator place."""

    events = []
    place = SimpleNamespace(name="board", acquired=None)
    target = SimpleNamespace(cleanup=lambda: events.append("cleanup"))

    class FakeLoop:
        def run_until_complete(self, result):
            return result

    session = SimpleNamespace(
        get_place=lambda name: place,
        gethostname=lambda: "test-host",
        getuser=lambda: "test-user",
        acquire=lambda: events.append("acquire"),
        get_acquired_place=lambda name: place,
        _get_target=lambda selected_place: target,
        release=lambda: events.append("release"),
        stop=lambda: events.append("stop"),
        close=lambda: events.append("close"),
        loop=FakeLoop(),
    )

    client = object.__new__(LabgridClient)
    client.coordinator = "coordinator.example:20408"
    client.place = place.name
    client._workflow_owner = None
    monkeypatch.setattr("hw_tests.labgrid.start_session", lambda *args, **kwargs: session)
    monkeypatch.setattr(client, "_configure_ssh", lambda *args: None)

    with pytest.raises(RuntimeError, match="test failure"), client.acquire():
        raise RuntimeError("test failure")

    assert events == ["acquire", "cleanup", "release", "stop", "close"]


def _session(places, resources):
    return SimpleNamespace(
        places={place.name: place for place in places},
        resources=resources,
        loop=SimpleNamespace(run_until_complete=lambda result: result),
        gethostname=lambda: "test-host",
        getuser=lambda: "test-user",
        stop=lambda: None,
        close=lambda: None,
    )


def _place(name, *matches):
    return SimpleNamespace(
        name=name,
        tags={"board": "sc598", "kind": "ezlite"},
        acquired=None,
        matches=[ResourceMatch.fromstr(match) for match in matches],
        get_remote_place_config=lambda: {"drivers": [{"SSHDriver": {"name": "ssh"}}]},
    )


_RESOURCES = {
    "lab-host": {
        "EZLITE-01": {"console": SimpleNamespace(cls="NetworkSerialPort", avail=False)},
        "EZLITE-02": {"console": SimpleNamespace(cls="NetworkSerialPort", avail=True)},
    },
}


def _client_for(monkeypatch, places, context):
    monkeypatch.setenv("LG_COORDINATOR", "coordinator.example:20408")
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    session = _session(places, _RESOURCES)
    monkeypatch.setattr("hw_tests.labgrid.start_session", lambda coordinator: session)
    return LabgridClient(context)


def test_labgrid_client_leaves_out_places_that_cannot_be_used(monkeypatch):
    places = [
        _place("EZLITE-01", "*/EZLITE-01/*"),
        _place("EZLITE-02", "*/EZLITE-03/*"),
        _place("EZLITE-03", "*/EZLITE-02/*"),
    ]

    assert _client_for(monkeypatch, places, {"needs": ["sc598", "ezlite"]}).place == "EZLITE-03"


def test_labgrid_client_fails_with_a_lab_error_when_no_place_is_usable(monkeypatch):
    """Say why, without the names of places, resources or lab hosts."""

    places = [_place("EZLITE-01", "*/EZLITE-01/*"), _place("EZLITE-02", "*/EZLITE-03/*")]

    with pytest.raises(LabError) as error:
        _client_for(monkeypatch, places, {"needs": ["sc598", "ezlite"]})

    assert str(error.value) == (
        "2 labgrid place(s) match needs ['sc598', 'ezlite'], but each misses a resource or "
        "has one that is not available. See labgrid-client -p <place> show."
    )



def _workflow_client(monkeypatch, env):
    """Return a client whose labgrid user is configured from ``env`` only."""

    monkeypatch.setattr("hw_tests.labgrid.environ", env)
    client = object.__new__(LabgridClient)
    client._configure_identity()
    return client


def _acquire_client(monkeypatch, places, events, acquire, attempt="1"):
    """Return a client of run 100 with a fake labgrid session.

    The client selected the first of ``places``. ``acquire`` is called with the
    name of the place to acquire.
    """

    class FakeLoop:
        def run_until_complete(self, result):
            return result

    def start_session(coordinator, extra):
        session = SimpleNamespace(
            args=extra["args"],
            loop=FakeLoop(),
            gethostname=lambda: "runner-host",
            getuser=lambda: client._workflow_owner,
            get_place=lambda name: places[name],
            get_acquired_place=lambda name: places[name],
            _get_target=lambda place: SimpleNamespace(cleanup=lambda: None),
            acquire=lambda: acquire(session.args.place),
            release_from=lambda: events.append(("release_from", session.args.acquired)),
            sync_with_coordinator=lambda: events.append("sync"),
            release=lambda: events.append(("release", session.args.place)),
            stop=lambda: None,
            close=lambda: None,
        )
        return session

    env = {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": attempt, "JOB_CHECK_RUN_ID": "8"}
    client = _workflow_client(monkeypatch, env)
    client.coordinator = "coordinator.example:20408"
    client.place = next(iter(places))
    monkeypatch.setattr("hw_tests.labgrid.start_session", start_session)
    monkeypatch.setattr(client, "_configure_ssh", lambda *args: None)
    return client


def test_labgrid_client_takes_over_with_release_from(monkeypatch):
    """Release a place of an earlier attempt only if that attempt still has it."""

    events = []
    previous = "runner-host/labgrid-client-100-1-7"
    places = {"board": SimpleNamespace(name="board", acquired=previous)}

    def acquire(name):
        events.append(("acquire", name))

    client = _acquire_client(monkeypatch, places, events, acquire, attempt="2")
    with client.acquire():
        pass

    assert events == [
        ("release_from", previous),
        ("acquire", "board"),
        ("release", "board"),
    ]


@pytest.mark.parametrize(
    ("acquired", "expected"),
    [
        ("runner-host/labgrid-client-100-1-7", True),
        ("runner-host/labgrid-client-100-2-7", False),
        ("runner-host/labgrid-client-100-3-7", False),
        ("runner-host/labgrid-client-1000-1-7", False),
    ],
)
def test_labgrid_client_takes_over_only_earlier_attempts(
    monkeypatch, acquired, expected
):
    """Take over places of earlier attempts of the run, not of its other jobs."""

    env = {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "2", "JOB_CHECK_RUN_ID": "8"}
    client = _workflow_client(monkeypatch, env)

    assert client._is_previous_workflow_owner(acquired) is expected


def test_labgrid_client_identity_is_per_job(monkeypatch):
    """Jobs of one run that run at the same time get different labgrid users."""

    owners = []
    for job in ("7", "8"):
        env = {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "2", "JOB_CHECK_RUN_ID": job}
        owner = _workflow_client(monkeypatch, env)._workflow_owner
        owners.append(owner)

        # A later client of the same job finds LG_USERNAME already set.
        assert env["LG_USERNAME"] == owner
        assert _workflow_client(monkeypatch, env)._workflow_owner == owner

    assert owners == ["labgrid-client-100-2-7", "labgrid-client-100-2-8"]


def test_labgrid_client_keeps_a_custom_lg_username(monkeypatch):
    """Do not override LG_USERNAME when the user set it."""

    env = {"GITHUB_RUN_ID": "100", "JOB_CHECK_RUN_ID": "7", "LG_USERNAME": "someone"}
    client = _workflow_client(monkeypatch, env)

    assert client._workflow_owner is None
    assert env["LG_USERNAME"] == "someone"


def test_labgrid_client_selects_again_when_another_job_acquires_first(monkeypatch):
    """Select another place when a job of the same run acquires it first."""

    events = []
    places = {
        "board-1": SimpleNamespace(name="board-1", acquired=None),
        "board-2": SimpleNamespace(name="board-2", acquired=None),
    }

    def acquire(name):
        if name == "board-1":
            # The other job acquires board-1 between selection and acquisition.
            places[name].acquired = "runner-host/labgrid-client-100-1-7"
            raise ServerError(f"Place {name} is already acquired")
        events.append(("acquire", name))

    client = _acquire_client(monkeypatch, places, events, acquire)
    monkeypatch.setattr(client, "_resolve_place", lambda: "board-2")

    with client.acquire():
        events.append("test")

    assert client.place == "board-2"
    assert events == ["sync", ("acquire", "board-2"), "test", ("release", "board-2")]


def test_labgrid_client_raises_acquire_errors_of_a_free_place(monkeypatch):
    """Do not select again when the place is still free, e.g. it is reserved."""

    events = []
    places = {"board": SimpleNamespace(name="board", acquired=None)}

    def acquire(name):
        raise ServerError(f"Place {name} was not reserved for labgrid-client-100-1-8")

    client = _acquire_client(monkeypatch, places, events, acquire)
    monkeypatch.setattr(
        client, "_resolve_place", lambda: pytest.fail("selected the place again")
    )

    with pytest.raises(ServerError, match="not reserved"), client.acquire():
        pytest.fail("acquired the place")

    assert events == ["sync"]
