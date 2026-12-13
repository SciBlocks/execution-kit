"""HapsBackend against a real HAPS: the devstack's ebservice, ebuffer and echo runtime.

Skipped when the devstack extra is not installed. These are the tests that say
the HAPS side of the library works — everything else runs on the fake.
"""

import time

import pytest

pytest.importorskip("ebservice")
pytest.importorskip("ebuffer")
pytest.importorskip("haps_runtime_executor")

from execution_kit import (  # noqa: E402
    HapsBackend,
    JobStore,
    NotAvailable,
    SignatureError,
    Status,
    collect,
)
from execution_kit.archive import digest  # noqa: E402
from execution_kit.devstack import DevStack  # noqa: E402
from execution_kit.devstack.echo import MIME_TYPE  # noqa: E402

pytestmark = pytest.mark.devstack


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    with DevStack(tmp_path_factory.mktemp("devstack")) as running:
        yield running


@pytest.fixture(scope="module")
def backend(stack):
    b = HapsBackend(stack.target())
    # The runtime publishes `echo` once it is up: wait for it.
    deadline = time.monotonic() + 60
    while True:
        try:
            if b.application("echo", MIME_TYPE).served:
                break
        except NotAvailable:
            pass
        if time.monotonic() > deadline:
            pytest.fail(f"echo never published: {stack.check() or 'see the devstack logs'}")
        time.sleep(0.5)
    yield b
    b.close()


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    (d / "sub").mkdir(parents=True)
    (d / "h2.yaml").write_text("dft: {hgrids: 0.4}\n")
    (d / "sub" / "posinp.xyz").write_text("2\n\nH 0 0 0\nH 0 0 0.74\n")
    return d


def _wait(backend, record, timeout=60):
    deadline = time.monotonic() + timeout
    while not record.status.terminal:
        assert time.monotonic() < deadline, f"still {record.transport_status} after {timeout}s"
        time.sleep(0.3)
        record = backend.poll(record)
    return record


def test_the_published_application_is_discovered_with_its_signature(backend):
    app = backend.application("echo", MIME_TYPE)
    assert app.arguments == ["text", "delay_s"]
    assert app.inputs == ["inputs.tar.gz"] and app.outputs == ["outputs.tar.gz"]
    assert app.code.startswith("execution-kit echo")
    assert app.served
    assert app in backend.applications()


def test_a_job_goes_out_whole_and_comes_back_whole(backend, run_dir, tmp_path):
    app = backend.application("echo", MIME_TYPE)
    store = JobStore(tmp_path / "jobs")
    record = store.save(backend.submit(
        app, {"delay_s": "0", "text": "hello"},                 # not in signature order
        {"inputs.tar.gz": {"h2.yaml": run_dir / "h2.yaml",
                           "sub/posinp.xyz": run_dir / "sub" / "posinp.xyz"}}))
    assert record.argv == ["hello", "0"]
    assert record.endpoint == backend.target_config.ebservice_url

    destination = tmp_path / "results"
    deadline = time.monotonic() + 60
    while not (store.get(record.handle).settled):
        assert time.monotonic() < deadline, store.get(record.handle).transport_status
        collect(store, lambda r: backend, lambda r: destination)
        time.sleep(0.3)
    done = store.get(record.handle)

    assert done.status is Status.COMPLETED and done.collected
    assert done.transport_status == "COMPLETED"
    assert done.results == {"exit_code": "0", "files": "2"}
    assert (destination / "args.txt").read_text() == "hello 0", "arguments in the right order"
    sent = (run_dir / "sub" / "posinp.xyz").read_bytes()
    assert (destination / "copy" / "sub" / "posinp.xyz").read_bytes() == sent
    assert done.outputs["outputs.tar.gz"]["copy/sub/posinp.xyz"] == digest(sent)
    assert done.inputs["inputs.tar.gz"]["sub/posinp.xyz"] == digest(sent)


def test_a_running_job_can_be_cancelled(backend, run_dir):
    app = backend.application("echo", MIME_TYPE)
    record = backend.submit(app, {"text": "slow", "delay_s": "30"},
                            {"inputs.tar.gz": {"h2.yaml": run_dir / "h2.yaml"}})
    backend.cancel(record)
    record = _wait(backend, record)
    assert record.status is Status.CANCELLED, record.transport_status


def test_a_signature_mismatch_never_reaches_the_server(backend, run_dir):
    app = backend.application("echo", MIME_TYPE)
    with pytest.raises(SignatureError):
        backend.submit(app, {"text": "x"}, {"inputs.tar.gz": {"h2.yaml": run_dir / "h2.yaml"}})


def test_an_unknown_application_is_not_available(backend):
    with pytest.raises(NotAvailable, match="no application"):
        backend.application("bigdft", "application/x-bigdft")



def test_outputs_whose_buffer_is_gone_are_recorded_as_lost_not_collected(
        backend, run_dir, tmp_path):
    """What an expired lifespan does, made deterministic by deleting the buffer.

    Measured on ebuffer 0.3.0: for about two seconds after deletion the buffer
    still answers, in state -1, with its former bytes. Without the state check
    this job is recorded as collected or as lost depending on how fast the
    collection runs — the test fails with `assert not True` when the check is
    removed.
    """
    app = backend.application("echo", MIME_TYPE)
    store = JobStore(tmp_path / "jobs")
    record = store.save(backend.submit(app, {"text": "late", "delay_s": "0"},
                                       {"inputs.tar.gz": {"h2.yaml": run_dir / "h2.yaml"}}))
    record = store.save(_wait(backend, record))
    assert record.status is Status.COMPLETED
    (output,) = backend._job(record).ebout
    backend.client.buffers.get(output).delete()

    (done,) = collect(store, lambda r: backend, lambda r: tmp_path / "results")

    assert not done.collected
    assert done.collection_error and "not collected in time" in done.collection_error
    assert done.settled, "lost for good: not polled for ever"


def test_the_agent_tools_run_a_job_on_a_real_haps(stack, tmp_path, monkeypatch):
    """run_* through the default, single-user resolver: targets.json and a key file."""
    import json as _json

    from execution_kit import set_resolver, tools

    target = stack.target()
    home = tmp_path / "home"
    (home / "keys").mkdir(parents=True)
    (home / "targets.json").write_text(_json.dumps({"default": "devstack", "targets": {"devstack": {
        "ebservice_url": target.ebservice_url, "ebuffer_url": target.ebuffer_url,
        "publisher": target.publisher, "username": target.username}}}))
    (home / "keys" / "devstack").write_text(target.password.get_secret_value())
    monkeypatch.setenv("EXECUTION_KIT_HOME", str(home))
    set_resolver(None)
    work = tmp_path / "work"
    (work / "run").mkdir(parents=True)
    (work / "run" / "h2.yaml").write_text("dft: {hgrids: 0.4}\n")

    listed = tools.run_applications(_root=str(work))
    out = tools.run_submit("echo", {"text": "bonjour", "delay_s": "0"}, directory="run",
                           files=["h2.yaml"], _root=str(work))
    handle = out.split()[1].rstrip(":")
    report = tools.run_result(handle, wait_s=120, _root=str(work))

    assert "echo" in listed and "served" in listed, listed
    assert report.startswith("[COMPLETED]"), report
    assert (work / "run" / "args.txt").read_text().split() == ["bonjour", "0"]


def _gone(backend, uuid, timeout=10):
    """Deleted: 404, or state -1 during the ~2 s ebuffer keeps answering."""
    from haps_client import MessageException
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            state = backend.client.buffers.get(uuid).state
        except MessageException as exc:
            if exc.status_code in (404, 410):
                return True
            raise
        if state is not None and int(state) < 0:
            return True
        time.sleep(0.3)
    return False


def test_buffers_are_released_once_nothing_will_read_them(backend, run_dir, tmp_path):
    """A shared server counts live buffers against the account: keeping each
    one for its full lifespan blocked every write after seven jobs."""
    app = backend.application("echo", MIME_TYPE)
    store = JobStore(tmp_path / "jobs")
    record = store.save(backend.submit(app, {"text": "tidy", "delay_s": "0"},
                                       {"inputs.tar.gz": {"h2.yaml": run_dir / "h2.yaml"}}))
    job = backend._job(record)
    (inp,), (out,) = job.ebin, job.ebout

    deadline = time.monotonic() + 60
    while not store.get(record.handle).settled:
        assert time.monotonic() < deadline, store.get(record.handle).transport_status
        collect(store, lambda r: backend, lambda r: tmp_path / "results")
        time.sleep(0.3)

    assert store.get(record.handle).collected
    assert (tmp_path / "results" / "args.txt").read_text() == "tidy 0"
    assert _gone(backend, inp), "input buffer kept after the job ended"
    assert _gone(backend, out), "output buffer kept after collection"


def test_a_cancelled_job_releases_its_output_buffers_too(backend, run_dir):
    app = backend.application("echo", MIME_TYPE)
    record = backend.submit(app, {"text": "slow", "delay_s": "30"},
                            {"inputs.tar.gz": {"h2.yaml": run_dir / "h2.yaml"}})
    (out,) = backend._job(record).ebout
    backend.cancel(record)
    record = _wait(backend, record)
    assert record.status is Status.CANCELLED
    assert _gone(backend, out)
