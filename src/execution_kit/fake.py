"""A backend that runs Python functions in place of published applications.

For the tests of whatever consumes this library: what is worth testing there
is the bridge — what is submitted, recorded, collected — not HAPS. It goes
through the same signature checks, the same packing and the same unpacking as
`HapsBackend`, so a consumer's test exercises the real record.

    def echo(arguments, inputs_dir, outputs_dir):
        (outputs_dir / "out.txt").write_text(arguments["text"])
        return {"exit_code": "0"}

    fake = FakeBackend(target="local")
    fake.publish(Application(name="echo", mime_type="x/echo", arguments=["text"],
                             inputs=["in.tar.gz"], outputs=["out.tar.gz"],
                             results=["exit_code"]), echo)
"""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import archive
from .backend import (
    ExecutionError,
    Inputs,
    NotAvailable,
    OutputsLost,
    argv,
    buffer_bytes,
    check_inputs,
    file_digests,
    new_handle,
    write_output,
)
from .model import Application, JobRecord, Status, is_archive, now

#: (arguments, directory holding the inputs, directory to write outputs into)
#: -> results. Raising fails the job, as a runtime error would.
Runner = Callable[[dict[str, str], Path, Path], Mapping[str, str]]


@dataclass
class _Job:
    app: Application
    arguments: dict[str, str]
    buffers: dict[str, bytes]
    status: Status = Status.PENDING
    detail: str = ""
    results: dict[str, str] = field(default_factory=dict)
    outputs: dict[str, bytes] = field(default_factory=dict)


class FakeBackend:
    kind = "fake"

    def __init__(self, target: str = "fake") -> None:
        self.target = target
        self._apps: dict[str, tuple[Application, Runner]] = {}
        self._jobs: dict[str, _Job] = {}

    def publish(self, app: Application, runner: Runner) -> Application:
        app = app.model_copy(update={"uuid": app.uuid or uuid.uuid4().hex})
        self._apps[app.uuid] = (app, runner)
        return app

    # ── discovery ────────────────────────────────────────────────────────

    def applications(self) -> list[Application]:
        return [app for app, _ in self._apps.values()]

    def application(self, name: str, mime_type: str | None = None) -> Application:
        for app, _ in self._apps.values():
            if app.name == name and (mime_type is None or app.mime_type == mime_type):
                return app
        raise NotAvailable(f"no application {name!r} on target {self.target!r}")

    # ── the four verbs ───────────────────────────────────────────────────

    def submit(self, app: Application, arguments: Mapping[str, str], inputs: Inputs, *,
               tags: list[str] | None = None, output_reserve_mb: int | None = None) -> JobRecord:
        ordered = argv(app, arguments)
        check_inputs(app, arguments, inputs)
        if not app.served:
            raise NotAvailable(f"{app.ref}: no runtime serves it")
        buffers = {name: buffer_bytes(name, inputs[name]) for name in app.inputs}
        job_id = uuid.uuid4().hex
        self._jobs[job_id] = _Job(app=app, arguments=dict(arguments), buffers=buffers)
        return JobRecord(
            handle=new_handle(), backend=self.kind, target=self.target,
            endpoint=f"fake://{self.target}", job_id=job_id,
            application=app, arguments=dict(arguments), argv=ordered,
            inputs={name: file_digests(inputs[name]) for name in app.inputs},
            input_buffers={name: archive.digest(data) for name, data in buffers.items()},
            tags=list(tags or []),
        )

    def run_pending(self) -> None:
        """Execute every pending job now: what a runtime would do eventually."""
        for job in self._jobs.values():
            if job.status is Status.PENDING:
                self._execute(job)

    def _execute(self, job: _Job) -> None:
        _, runner = self._apps[job.app.uuid]
        with tempfile.TemporaryDirectory(prefix="execution-kit-fake-") as tmp:
            given, made = Path(tmp) / "inputs", Path(tmp) / "outputs"
            given.mkdir()
            made.mkdir()
            for name, data in job.buffers.items():
                write_output(name, data, given)
            try:
                job.results = {k: str(v) for k, v in runner(job.arguments, given, made).items()}
                job.status = Status.COMPLETED
            except Exception as exc:
                job.status, job.detail = Status.FAILED, str(exc)
                return
            produced = {p.relative_to(made).as_posix(): p
                        for p in sorted(made.rglob("*")) if p.is_file()}
            for name in job.app.outputs:
                if is_archive(name):
                    job.outputs[name] = archive.pack(produced)
                else:
                    path = produced.get(name)
                    job.outputs[name] = path.read_bytes() if path else b""

    def expire(self, record: JobRecord) -> None:
        """Destroy a job's output buffers, as a lifespan running out would."""
        self._jobs[record.job_id].outputs = {}

    def poll(self, record: JobRecord) -> JobRecord:
        job = self._jobs[record.job_id]
        update: dict = {"status": job.status, "transport_status": job.status.value.upper(),
                        "transport_detail": job.detail}
        if job.status.terminal:
            update["results"] = dict(job.results)
            if record.finished_at is None:
                update["finished_at"] = now()
        return record.model_copy(update=update)

    def fetch(self, record: JobRecord, into: Path) -> JobRecord:
        if record.status is not Status.COMPLETED:
            raise ExecutionError(f"{record.handle} is {record.status.value}: nothing to fetch")
        job = self._jobs[record.job_id]
        if not job.outputs and job.app.outputs:
            raise OutputsLost(f"the outputs of {record.handle} are gone")
        outputs, buffers = {}, {}
        for name in job.app.outputs:
            data = job.outputs[name]
            buffers[name] = archive.digest(data)
            outputs[name] = write_output(name, data, Path(into))
        return record.model_copy(update={"outputs": outputs, "output_buffers": buffers,
                                         "destination": str(into), "collected_at": now()})

    def cancel(self, record: JobRecord) -> None:
        job = self._jobs[record.job_id]
        if not job.status.terminal:
            job.status = Status.CANCELLED
