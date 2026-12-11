"""The verbs, the record and the collection, on the fake backend."""

import pytest

from execution_kit import (
    Application,
    FakeBackend,
    InputRefused,
    JobStore,
    NotAvailable,
    SignatureError,
    Status,
    collect,
)
from execution_kit.archive import digest

ECHO = Application(
    name="echo", mime_type="application/x-echo", code="echo $name",
    arguments=["name", "timeout"], inputs=["inputs.tar.gz"], outputs=["outputs.tar.gz"],
    results=["exit_code", "files"],
    accepts={"inputs.tar.gz": ["{name}.yaml", "posinp.*"]},
)


def echo(arguments, given, made):
    """Copies its inputs, writes its arguments: enough to see what arrived."""
    for path in given.rglob("*"):
        if path.is_file():
            (made / f"copy-{path.name}").write_bytes(path.read_bytes())
    (made / "args.txt").write_text(f"{arguments['name']} {arguments['timeout']}")
    return {"exit_code": "0", "files": str(sum(1 for p in given.rglob('*') if p.is_file()))}


@pytest.fixture
def fake():
    backend = FakeBackend(target="local")
    backend.publish(ECHO, echo)
    return backend


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    (d / "h2.yaml").write_text("dft: {hgrids: 0.4}\n")
    (d / "posinp.xyz").write_text("2\n\nH 0 0 0\nH 0 0 0.74\n")
    return d


def _inputs(run_dir, *names):
    return {"inputs.tar.gz": {n: run_dir / n for n in names}}


def test_arguments_are_given_by_name_and_sent_in_the_publishers_order(fake, run_dir):
    app = fake.application("echo")
    record = fake.submit(app, {"timeout": "60", "name": "h2"},
                         _inputs(run_dir, "h2.yaml", "posinp.xyz"))
    assert record.argv == ["h2", "60"]


@pytest.mark.parametrize("arguments, word", [({"name": "h2"}, "missing"),
                                             ({"name": "h2", "timeout": "1", "x": "y"}, "unknown")])
def test_an_argument_missing_or_unknown_is_refused_before_anything_is_sent(
        fake, run_dir, arguments, word):
    with pytest.raises(SignatureError, match=word):
        fake.submit(fake.application("echo"), arguments, _inputs(run_dir, "h2.yaml"))


def test_a_file_the_application_does_not_accept_is_refused(fake, run_dir):
    (run_dir / "run.sh").write_text("rm -rf ~\n")
    with pytest.raises(InputRefused, match="run.sh"):
        fake.submit(fake.application("echo"), {"name": "h2", "timeout": "1"},
                    _inputs(run_dir, "h2.yaml", "run.sh"))


def test_accept_patterns_read_the_arguments(fake, run_dir):
    """`{name}.yaml` accepts h2.yaml for name=h2, and refuses it for another run."""
    with pytest.raises(InputRefused):
        fake.submit(fake.application("echo"), {"name": "other", "timeout": "1"},
                    _inputs(run_dir, "h2.yaml"))


def test_the_record_holds_the_digest_of_every_file_sent(fake, run_dir):
    record = fake.submit(fake.application("echo"), {"name": "h2", "timeout": "1"},
                         _inputs(run_dir, "h2.yaml", "posinp.xyz"))
    assert record.inputs["inputs.tar.gz"] == {
        "h2.yaml": digest((run_dir / "h2.yaml").read_bytes()),
        "posinp.xyz": digest((run_dir / "posinp.xyz").read_bytes()),
    }
    assert record.input_buffers["inputs.tar.gz"].startswith("sha256:")
    assert record.application.code == "echo $name", "the command is snapshotted"


def test_an_application_nothing_serves_is_refused(fake, run_dir):
    idle = fake.publish(ECHO.model_copy(update={"name": "idle", "served": False}), echo)
    with pytest.raises(NotAvailable, match="no runtime"):
        fake.submit(idle, {"name": "h2", "timeout": "1"}, _inputs(run_dir, "h2.yaml"))


def test_collection_brings_the_outputs_home_and_records_them(fake, run_dir, tmp_path):
    store = JobStore(tmp_path / "jobs")
    record = store.save(fake.submit(fake.application("echo"), {"name": "h2", "timeout": "60"},
                                    _inputs(run_dir, "h2.yaml", "posinp.xyz")))
    destination = tmp_path / "results"

    (waiting,) = collect(store, lambda r: fake, lambda r: destination)
    assert waiting.status is Status.PENDING and waiting.transport_status == "PENDING"
    assert not waiting.collected and not destination.exists()
    fake.run_pending()
    (done,) = collect(store, lambda r: fake, lambda r: destination)

    assert done.status is Status.COMPLETED and done.collected and done.settled
    assert done.results == {"exit_code": "0", "files": "2"}
    assert (destination / "args.txt").read_text() == "h2 60"
    assert set(done.outputs["outputs.tar.gz"]) == {"args.txt", "copy-h2.yaml",
                                                   "copy-posinp.xyz"}
    assert store.get(record.handle) == done, "what was collected is what is stored"
    assert store.unsettled() == []


def test_outputs_that_expired_are_recorded_as_lost_not_as_collected(fake, run_dir, tmp_path):
    store = JobStore(tmp_path / "jobs")
    record = store.save(fake.submit(fake.application("echo"), {"name": "h2", "timeout": "1"},
                                    _inputs(run_dir, "h2.yaml")))
    fake.run_pending()
    fake.expire(record)

    (done,) = collect(store, lambda r: fake, lambda r: tmp_path / "results")

    assert not done.collected
    assert "gone" in done.collection_error
    assert done.settled, "lost for good: it must not be polled for ever"


def test_a_failed_job_is_settled_with_its_reason(fake, run_dir, tmp_path):
    def broken(arguments, given, made):
        raise RuntimeError("segmentation fault")
    app = fake.publish(ECHO.model_copy(update={"name": "broken"}), broken)
    store = JobStore(tmp_path / "jobs")
    store.save(fake.submit(app, {"name": "h2", "timeout": "1"}, _inputs(run_dir, "h2.yaml")))
    fake.run_pending()

    (done,) = collect(store, lambda r: fake, lambda r: tmp_path / "results")

    assert done.status is Status.FAILED and done.settled
    assert done.transport_detail == "segmentation fault"


def test_a_job_whose_target_is_gone_is_left_alone(fake, run_dir, tmp_path):
    store = JobStore(tmp_path / "jobs")
    store.save(fake.submit(fake.application("echo"), {"name": "h2", "timeout": "1"},
                           _inputs(run_dir, "h2.yaml")))
    assert collect(store, lambda r: None, lambda r: tmp_path) == []
    assert len(store.unsettled()) == 1


def test_a_cancelled_job_is_settled(fake, run_dir, tmp_path):
    store = JobStore(tmp_path / "jobs")
    record = store.save(fake.submit(fake.application("echo"), {"name": "h2", "timeout": "1"},
                                    _inputs(run_dir, "h2.yaml")))
    fake.cancel(record)
    (done,) = collect(store, lambda r: fake, lambda r: tmp_path)
    assert done.status is Status.CANCELLED and done.settled


def test_the_store_refuses_a_handle_that_is_a_path(tmp_path):
    with pytest.raises(ValueError):
        JobStore(tmp_path).path("../../etc/passwd")
