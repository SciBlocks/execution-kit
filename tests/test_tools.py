"""The agent tools, on the fake backend: local files, a host's resolver, one resolver per process."""

import importlib.util
import json
import sys

import pytest

import execution_kit.tools as tools
from execution_kit import (
    Application,
    Context,
    ContextRefused,
    FakeBackend,
    JobStore,
    set_backend_factory,
    set_resolver,
)

KEY = "key-that-must-never-be-shown"

ECHO = Application(
    name="echo", mime_type="application/x-echo", code="echo --published",
    arguments=["name", "timeout"], inputs=["inputs.tar.gz"], outputs=["outputs.tar.gz"],
    results=["exit_code"], accepts={"inputs.tar.gz": ["{name}.yaml", "*.xyz"]},
)


def _echo(arguments, given, made):
    for path in given.rglob("*"):
        if path.is_file():
            (made / f"out-{path.name}").write_bytes(path.read_bytes())
    (made / f"log-{arguments['name']}.yaml").write_text(f"timeout: {arguments['timeout']}\n")
    return {"exit_code": "0"}


@pytest.fixture()
def fakes():
    built: dict[str, FakeBackend] = {}

    def factory(target):
        fake = built.setdefault(target.name, FakeBackend(target=target.name))
        if not fake.applications():
            fake.publish(ECHO, _echo)
        fake.seen_target = target
        return fake

    set_backend_factory(factory)
    set_resolver(None)
    yield built
    set_backend_factory(None)
    set_resolver(None)


@pytest.fixture()
def local(tmp_path, monkeypatch, fakes):
    """A single user's own machine: targets.json and a key file."""
    home = tmp_path / "home"
    (home / "keys").mkdir(parents=True)
    (home / "targets.json").write_text(json.dumps({"default": "laptop", "targets": {"laptop": {
        "ebservice_url": "http://127.0.0.1:8100/api/v1",
        "ebuffer_url": "http://127.0.0.1:8101/api/v1"}}}))
    (home / "keys" / "laptop").write_text(KEY + "\n")
    monkeypatch.setenv("EXECUTION_KIT_HOME", str(home))
    work = tmp_path / "work"
    work.mkdir()
    return home, work


def _inputs(directory):
    (directory / "h2.yaml").write_text("dft: {hgrids: 0.4}\n")
    (directory / "posinp.xyz").write_text("2 angstroem\nfree\nH 0 0 0\nH 0 0 0.74\n")
    (directory / "notes.txt").write_text("not an input\n")


# ── local: one user, files under EXECUTION_KIT_HOME ─────────────────────────


def test_a_job_goes_out_and_comes_back_into_its_directory(local, fakes):
    home, work = local
    run = work / "h2"
    run.mkdir()
    _inputs(run)

    out = tools.run_submit("echo", {"timeout": "60", "name": "h2"}, directory="h2", _root=str(work))
    assert out.startswith("[SUBMITTED]"), out
    (record,) = list(JobStore(home / "jobs"))
    assert set(record.inputs["inputs.tar.gz"]) == {"h2.yaml", "posinp.xyz"}, \
        "only what the application accepts is sent"
    assert fakes["laptop"].seen_target.api_key.get_secret_value() == KEY

    fakes["laptop"].run_pending()
    report = tools.run_result(record.handle, wait_s=0, _root=str(work))

    assert report.startswith("[COMPLETED]") and "exit_code=0" in report, report
    assert (run / "log-h2.yaml").read_text() == "timeout: 60\n"
    assert KEY not in out + report


def test_applications_are_listed_and_the_key_is_not(local):
    _, work = local
    out = tools.run_applications(_root=str(work))
    assert "echo" in out and "['name', 'timeout']" in out and KEY not in out


def test_without_a_target_the_agent_is_told_where_the_user_declares_one(tmp_path, monkeypatch, fakes):
    monkeypatch.setenv("EXECUTION_KIT_HOME", str(tmp_path / "empty"))
    out = tools.run_applications(_root=str(tmp_path))
    assert out.startswith("[NO TARGET]") and "targets.json" in out


def test_without_a_key_the_agent_is_told_so(local):
    home, work = local
    (home / "keys" / "laptop").unlink()
    assert tools.run_applications(_root=str(work)).startswith("[NO KEY]")


def test_an_invalid_target_is_a_refusal_not_a_traceback(local):
    home, work = local
    (home / "targets.json").write_text(json.dumps(
        {"default": "laptop", "targets": {"laptop": {"ebservice_url": "x", "colour": "red"}}}))
    out = tools.run_applications(_root=str(work))
    assert out.startswith("[ERROR]") and "invalid" in out


def test_a_directory_leaving_the_working_directory_is_refused(local):
    _, work = local
    out = tools.run_submit("echo", {"name": "h2", "timeout": "1"}, directory="..", _root=str(work))
    assert out.startswith("[ERROR]") and "relative" in out


def test_a_missing_argument_is_reported_not_sent(local):
    home, work = local
    _inputs(work)
    out = tools.run_submit("echo", {"name": "h2"}, _root=str(work))
    assert out.startswith("[ERROR]") and "missing ['timeout']" in out
    assert list(JobStore(home / "jobs")) == []


def test_arguments_sent_as_json_text_are_accepted(local):
    _, work = local
    _inputs(work)
    out = tools.run_submit("echo", '{"name": "h2", "timeout": "5"}', _root=str(work))
    assert out.startswith("[SUBMITTED]"), out


def test_a_cancelled_job_says_so(local):
    home, work = local
    _inputs(work)
    tools.run_submit("echo", {"name": "h2", "timeout": "1"}, _root=str(work))
    (record,) = list(JobStore(home / "jobs"))
    assert tools.run_cancel(record.handle, _root=str(work)).startswith("cancellation")
    assert tools.run_result(record.handle, wait_s=0, _root=str(work)).startswith("[CANCELLED]")


def test_without_a_bound_root_nothing_runs(fakes):
    assert tools.run_applications().startswith("[ERROR]")


# ── a host's resolver ───────────────────────────────────────────────────────


def _host(tmp_path, fakes):
    """Two users under one workspace root; the user is the first component of _root."""
    workspace = tmp_path / "workspace"

    def resolver(root):
        try:
            user = root.relative_to(workspace).parts[0]
        except (ValueError, IndexError):
            raise ContextRefused("this agent works outside the platform's workspaces") from None
        mine = (workspace / user).resolve()
        fake = fakes.setdefault(user, FakeBackend(target="cluster"))
        if not fake.applications():
            fake.publish(ECHO, _echo)
        return Context(
            store=JobStore(tmp_path / "registry" / user),
            backend_for=lambda name: fake,
            unavailable=lambda: "[NO TARGET] set one in the platform",
            may_write=lambda path: path.resolve().is_relative_to(mine),
            tags=(f"user::{user}",),
        )

    set_resolver(resolver)
    return workspace


def test_the_host_decides_whose_registry_and_target(tmp_path, fakes):
    workspace = _host(tmp_path, fakes)
    alice = workspace / "alice" / "pack"
    alice.mkdir(parents=True)
    _inputs(alice)
    tools.run_submit("echo", {"name": "h2", "timeout": "1"}, _root=str(alice))

    (record,) = list(JobStore(tmp_path / "registry" / "alice"))
    assert record.tags == ["user::alice"]
    bob = workspace / "bob"
    bob.mkdir(parents=True)
    assert tools.run_result(record.handle, wait_s=0, _root=str(bob)).startswith("[ERROR] no job")


def test_the_host_refusal_reaches_the_agent(tmp_path, fakes):
    _host(tmp_path, fakes)
    out = tools.run_applications(_root=str(tmp_path / "elsewhere"))
    assert out == "[ERROR] this agent works outside the platform's workspaces"


def test_an_edited_destination_is_not_written(tmp_path, fakes):
    workspace = _host(tmp_path, fakes)
    alice = workspace / "alice"
    alice.mkdir(parents=True)
    _inputs(alice)
    tools.run_submit("echo", {"name": "h2", "timeout": "1"}, _root=str(alice))
    store = JobStore(tmp_path / "registry" / "alice")
    (record,) = list(store)
    store.save(record.model_copy(update={"destination": str(tmp_path / "elsewhere")}))
    fakes["alice"].run_pending()

    after = tools.run_result(record.handle, wait_s=0, _root=str(alice))

    assert not after.startswith("[COMPLETED] job") or "not written back yet" in after
    assert not (tmp_path / "elsewhere").exists()
    assert not store.get(record.handle).collected, "a record edited since submission is left alone"


def test_a_copy_loaded_by_path_sees_the_same_resolver(tmp_path, fakes):
    """agent-slapsci loads `file:` entries as fresh module objects: the resolver
    must not live in them, or a pack spelling the entry that way would run on the
    local files of whatever machine hosts it."""
    workspace = _host(tmp_path, fakes)
    spec = importlib.util.spec_from_file_location("tools_copy", tools.__file__)
    copy = importlib.util.module_from_spec(spec)
    sys.modules["tools_copy"] = copy
    spec.loader.exec_module(copy)
    alice = workspace / "alice"
    alice.mkdir(parents=True)

    assert copy is not tools
    assert copy.run_applications(_root=str(alice)).startswith("execution target: cluster")
