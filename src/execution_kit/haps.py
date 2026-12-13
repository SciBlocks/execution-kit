"""The four verbs on HAPS: published applications, ephemeral buffers.

A maintainer publishes an application whose command is fixed; a job sends only
named arguments and input buffers. Where it runs is whichever runtime serves
the application's MIME type — a runtime on the user's own machine makes the
calculation local, one on a cluster makes it remote, and nothing here changes.

Credentials are the target's, held by this object and never returned: the
caller binds a backend into an agent's tools, and the agent never sees the key.
"""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Mapping
from pathlib import Path

from haps_client import HapsClient, MessageException
from pydantic import BaseModel, ConfigDict, SecretStr, model_validator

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
from .model import Application, JobRecord, Status, now

log = logging.getLogger(__name__)

# HAPS run statuses, mapped onto the five every transport shares.
_STATUS = {
    "INITIALIZED": Status.PENDING,
    "PENDING": Status.PENDING,
    "PROCESSING": Status.RUNNING,
    "SUSPENDED": Status.RUNNING,
    "COMPLETED": Status.COMPLETED,
    "FAILED": Status.FAILED,
    "CANCELLED": Status.CANCELLED,
    "STOPPED": Status.CANCELLED,
}
#: ebcommon's HapsStateEnum: below 0 is deleted or in error; `binded` means a
#: runtime serves the application's MIME type.
_BINDED = 4
_MIB = 1024 * 1024


class Target(BaseModel):
    """Where jobs go: a HAPS (ebservice + ebuffer) and the account that submits.

    Authentication is an API key, or a username and password (the local
    development stack, which authenticates against a password file).
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    ebservice_url: str
    ebuffer_url: str
    api_key: SecretStr | None = None
    username: str | None = None
    password: SecretStr | None = None
    #: Only applications this publisher (an email) published. None: anyone's.
    publisher: str | None = None
    #: The instance suffix that selects a runtime: `<mime_type>-<instance>`.
    instance: str = ""
    insecure_skip_tls_verify: bool = False
    #: A buffer is destroyed after this, whatever happens. Servers cap it
    #: (3600 s on the ones known): outputs must be collected within it.
    buffer_lifespan_s: int = 3600
    #: Room reserved per output buffer, unless a submission asks for another.
    output_reserve_mb: int = 1024
    timeout_s: int = 30

    @model_validator(mode="after")
    def _one_way_to_authenticate(self) -> "Target":
        password = self.username is not None and self.password is not None
        if (self.api_key is None) == (not password):
            raise ValueError(f"target {self.name!r}: give an api_key, or a username and "
                             "password — exactly one of the two")
        return self

    def mime(self, mime_type: str) -> str:
        """The MIME type on this target: with the instance suffix, once."""
        if self.instance and not mime_type.endswith(f"-{self.instance}"):
            return f"{mime_type}-{self.instance}"
        return mime_type

    def client_kwargs(self) -> dict:
        auth = ({"token": self.api_key.get_secret_value()} if self.api_key is not None else
                {"username": self.username, "password": self.password.get_secret_value()})  # type: ignore[union-attr]
        return {"ebservice_url": self.ebservice_url, "ebuffer_url": self.ebuffer_url,
                "timeout": self.timeout_s,
                "insecure_skip_tls_verify": self.insecure_skip_tls_verify, **auth}


def _application(ms, publisher: str | None) -> Application:
    state = ms.state
    runtime = ms.runtime_uuid
    if isinstance(runtime, list):
        runtime = next((r for r in runtime if r), None)
    return Application(
        name=ms.name,
        mime_type=ms.mime_type,
        uuid=ms.uuid,
        publisher=publisher,
        code=" ".join((ms.code or "").split()),
        arguments=list(ms.argument_names or []),
        inputs=list(ms.ebin_names or []),
        outputs=list(ms.ebout_names or []),
        results=list(ms.result_names or []),
        state=state.name if state is not None else "",
        served=bool(runtime) or (state is not None and int(state) == _BINDED),
        tags=list(ms.tags or []),
    )


def _error(what: str, exc: Exception) -> ExecutionError:
    return ExecutionError(f"{what}: the HAPS answered {exc}")


class HapsBackend:
    kind = "haps"

    def __init__(self, target: Target, client: HapsClient | None = None) -> None:
        self.target_config = target
        self.target = target.name
        self.client = client or HapsClient(**target.client_kwargs())

    def __repr__(self) -> str:
        return f"<HapsBackend target={self.target!r} {self.target_config.ebservice_url}>"

    def close(self) -> None:
        self.client.close()

    # ── discovery ────────────────────────────────────────────────────────

    def applications(self) -> list[Application]:
        publisher = self.target_config.publisher
        try:
            found = self.client.mservices.find(owner=publisher)
        except MessageException as exc:
            raise _error("listing applications", exc) from exc
        return [_application(ms, publisher) for ms in found
                if ms.state is not None and int(ms.state) >= 0]

    def application(self, name: str, mime_type: str | None = None) -> Application:
        publisher = self.target_config.publisher
        mime = self.target_config.mime(mime_type) if mime_type else None
        try:
            found = [ms for ms in self.client.mservices.find(name=name, mime_type=mime,
                                                             owner=publisher)
                     if ms.state is not None and int(ms.state) >= 0]
        except MessageException as exc:
            raise _error(f"looking up {name}", exc) from exc
        if not found:
            who = f" by {publisher}" if publisher else ""
            raise NotAvailable(
                f"no application {name!r}{f' ({mime})' if mime else ''} is published{who} on "
                f"target {self.target!r} ({self.target_config.ebservice_url})")
        return _application(found[-1], publisher)

    # ── the four verbs ───────────────────────────────────────────────────

    def submit(
        self,
        app: Application,
        arguments: Mapping[str, str],
        inputs: Inputs,
        *,
        tags: list[str] | None = None,
        output_reserve_mb: int | None = None,
    ) -> JobRecord:
        ordered = argv(app, arguments)
        check_inputs(app, arguments, inputs)
        if not app.served:
            raise NotAvailable(f"{app.ref} is published on target {self.target!r} but no "
                               "runtime serves it: a job would wait for one indefinitely")
        cfg = self.target_config
        all_tags = ["via::execution-kit", f"target::{self.target}", *(tags or [])]
        reserve = (output_reserve_mb or cfg.output_reserve_mb) * _MIB
        created: list = []
        try:
            ebin, input_buffers, digests = [], {}, {}
            for name in app.inputs:                       # the publisher's order
                data = buffer_bytes(name, inputs[name])
                buf = self.client.buffers.create(reserved_size=max(len(data), 1),
                                                 lifespan=cfg.buffer_lifespan_s, tags=all_tags)
                created.append(buf)
                buf.fill(data)
                ebin.append(buf.uuid)
                input_buffers[name] = archive.digest(data)
                digests[name] = file_digests(inputs[name])
            ebout = []
            for _ in app.outputs:
                buf = self.client.buffers.create(reserved_size=reserve,
                                                 lifespan=cfg.buffer_lifespan_s, tags=all_tags)
                created.append(buf)
                ebout.append(buf.uuid)
            body = {"arguments": ordered, "ebin": ebin, "ebout": ebout, "tags": all_tags}
            try:
                job = self.client.mservices.create_job(app.uuid, body)
            except MessageException as exc:
                if exc.status_code != 404:
                    raise
                # Republished since it was looked up: same name, new uuid.
                fresh = self.application(app.name, app.mime_type)
                if fresh.arguments != app.arguments or fresh.inputs != app.inputs \
                        or fresh.outputs != app.outputs:
                    raise ExecutionError(f"{app.ref} was republished with another signature "
                                         "since it was looked up: look it up again") from exc
                app = fresh
                job = self.client.mservices.create_job(app.uuid, body)
        except MessageException as exc:
            for buf in created:
                try:
                    buf.delete()
                except Exception:                        # best effort: they expire anyway
                    pass
            raise _error(f"submitting to {app.ref}", exc) from exc
        record = JobRecord(
            handle=new_handle(), backend=self.kind, target=self.target,
            endpoint=self.target_config.ebservice_url, job_id=job.uuid,
            application=app, arguments=dict(arguments), argv=ordered, inputs=digests,
            input_buffers=input_buffers, tags=all_tags,
        )
        log.info("%s: submitted %s to %s as job %s", record.handle, app.ref, self.target, job.uuid)
        return record

    def _job(self, record: JobRecord):
        try:
            return self.client.mservices.get_job(record.application.uuid, record.job_id)
        except MessageException as exc:
            raise _error(f"reading job {record.job_id}", exc) from exc

    def _release(self, uuids, what: str, record: JobRecord) -> None:
        """Delete buffers nothing will read again. Best effort: they expire anyway.

        Buffers are not free while they live. Measured on a shared test server:
        an account holding 7 output buffers of 256 MB had every further write
        refused with HTTP 409 (`BackendWriteError`) — 11 KB into a buffer that
        reported room for them — until the lifespan ran out an hour later. An
        agent submitting a dozen dry runs at once filled that in a minute.
        """
        for uuid in uuids or []:
            try:
                self.client.buffers.delete(uuid)
            except MessageException as exc:
                if exc.status_code not in (404, 410):          # already gone is fine
                    log.warning("%s: could not delete %s buffer %s: %s",
                                record.handle, what, uuid, exc)
            except Exception as exc:                          # never fail a poll for this
                log.warning("%s: could not delete %s buffer %s: %s",
                            record.handle, what, uuid, exc)

    def poll(self, record: JobRecord) -> JobRecord:
        job = self._job(record)
        raw = job.run_status.value if job.run_status is not None else "PENDING"
        status = _STATUS.get(raw, Status.PENDING)
        if status.terminal and not record.status.terminal:
            # The runtime has read its inputs for good. Outputs go too when the
            # job did not complete: nothing will ever be collected from them.
            self._release(job.ebin, "input", record)
            if status is not Status.COMPLETED:
                self._release(job.ebout, "output", record)
        update: dict = {"status": status, "transport_status": raw,
                        "transport_detail": job.run_desc or ""}
        if status.terminal:
            update["results"] = dict(zip(record.application.results, job.results or [],
                                         strict=False))
            user_data = (job.metadata or {}).get("user_data") or {}
            update["runtime"] = user_data.get("runtime") or {}
            if record.finished_at is None:
                update["finished_at"] = now()
        return record.model_copy(update=update)

    def fetch(self, record: JobRecord, into: Path) -> JobRecord:
        if record.status is not Status.COMPLETED:
            raise ExecutionError(f"{record.handle} is {record.status.value}: only a completed "
                                 "job has outputs to fetch")
        job = self._job(record)
        outputs, buffers = {}, {}
        into = Path(into)
        for name, buf_uuid in zip(record.application.outputs, job.ebout or [], strict=False):
            lost = OutputsLost(
                f"output {name!r} of {record.handle} is gone from the buffer service "
                f"(buffers are destroyed {self.target_config.buffer_lifespan_s} s after "
                "submission): it was not collected in time")
            with tempfile.TemporaryDirectory(prefix="execution-kit-") as tmp:
                spool = Path(tmp) / "buffer"
                try:
                    buf = self.client.buffers.get(buf_uuid)
                    # Measured on ebuffer 0.3.0: for about two seconds after its
                    # deletion a buffer still answers, in state -1, with its former
                    # bytes; then 404. The service has declared it destroyed, so
                    # its content is not relied on: a record would otherwise rest
                    # on a window nobody guarantees, and say "collected" or "lost"
                    # depending on a race.
                    if buf.state is not None and int(buf.state) < 0:
                        raise lost
                    buf.fetch(spool)
                except MessageException as exc:
                    if exc.status_code in (404, 410):
                        raise lost from exc
                    raise _error(f"reading output {name!r}", exc) from exc
                buffers[name] = archive.file_digest(spool)
                try:
                    outputs[name] = write_output(name, spool, into)
                except archive.ArchiveError as exc:
                    # Final: the runtime wrote something that is not what the
                    # application declares, and reading it again will not help.
                    raise OutputsLost(f"output {name!r} of {record.handle} is unreadable: "
                                      f"{exc}") from exc
        # Collected and digested: the record now says what the buffers held.
        self._release(job.ebout, "output", record)
        return record.model_copy(update={"outputs": outputs, "output_buffers": buffers,
                                         "destination": str(into), "collected_at": now(),
                                         "collection_error": None})

    def cancel(self, record: JobRecord) -> None:
        job = self._job(record)
        try:
            job.cancel()
        except MessageException as exc:
            raise _error(f"cancelling job {record.job_id}", exc) from exc
