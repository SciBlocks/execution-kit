"""What can run, and the one record of what ran.

`Application` is what a maintainer published: its command is fixed, and the
submitter only fills its signature. `JobRecord` is everything provenance and a
capsule need to know about one job. It is written by this library alone — a
consumer that needs a fact about a job reads it here, never from a transport's
own files or from a tool's answer to a model.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

#: An input or output whose name ends with one of these is a tar.gz of several
#: files; any other name is one file, carried as is.
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz")


def is_archive(name: str) -> bool:
    return name.endswith(ARCHIVE_SUFFIXES)


def now() -> datetime:
    return datetime.now(timezone.utc)


class Status(StrEnum):
    """Where a job stands, in the five states every transport can be mapped to."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in (Status.COMPLETED, Status.FAILED, Status.CANCELLED)


class Application(BaseModel):
    """A published application: its identity and its signature.

    Discovered on a target, never declared by an agent. The signature is in
    the publisher's order, which is the only order the transport understands:
    a job states its arguments by NAME and `signature` puts them in place.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    mime_type: str
    uuid: str = ""
    #: Whose application this is: the publisher's email, when known.
    publisher: str | None = None
    #: The command as published, image digest included. Snapshotted into every
    #: job, so a record says what ran even after the application is republished.
    code: str = ""
    arguments: list[str] = Field(default_factory=list)
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    results: list[str] = Field(default_factory=list)
    #: Per input, the names a file may have (`fnmatch` patterns, `{argument}`
    #: substituted). Empty: no pre-check here — the runtime still checks.
    accepts: dict[str, list[str]] = Field(default_factory=dict)
    #: The transport's own word for the application's state (e.g. `binded`).
    state: str = ""
    #: Whether a runtime currently serves it. False: a job would wait forever.
    served: bool = True
    description: str = ""
    tags: list[str] = Field(default_factory=list)

    @property
    def ref(self) -> str:
        return f"{self.name} ({self.mime_type})"


class JobRecord(BaseModel):
    """One job, from submission to collection.

    Digests are `sha256:<hex>`, the format the platform's object store and
    provenance records already use.
    """

    model_config = ConfigDict(extra="forbid")

    #: This library's name for the job: unique across targets and transports.
    handle: str
    #: The transport ("haps", "fake") and the execution target it went to.
    backend: str
    target: str
    #: Where the transport is (the ebservice URL, for HAPS). The target's name
    #: is the user's label and may later point elsewhere; this does not move.
    endpoint: str = ""
    #: The transport's own id for the job.
    job_id: str
    #: The application as it was when the job was submitted.
    application: Application
    #: By name, as given; `argv` is what was actually sent, in order.
    arguments: dict[str, str]
    argv: list[str]
    #: Per input: member name -> digest of each file sent, and the digest of
    #: the bytes of the buffer itself.
    inputs: dict[str, dict[str, str]] = Field(default_factory=dict)
    input_buffers: dict[str, str] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)

    status: Status = Status.PENDING
    #: The transport's own status word and description, kept verbatim.
    transport_status: str = ""
    transport_detail: str = ""
    results: dict[str, str] = Field(default_factory=dict)
    #: What the runtime reported about the execution (elapsed time, command…).
    runtime: dict = Field(default_factory=dict)

    #: Filled by collection: where the outputs were written, and what they were.
    destination: str | None = None
    outputs: dict[str, dict[str, str]] = Field(default_factory=dict)
    output_buffers: dict[str, str] = Field(default_factory=dict)
    #: Why collection could not happen, when it could not. A job whose outputs
    #: are lost says so here rather than looking collected.
    collection_error: str | None = None

    submitted_at: datetime = Field(default_factory=now)
    finished_at: datetime | None = None
    collected_at: datetime | None = None

    @property
    def collected(self) -> bool:
        return self.collected_at is not None

    @property
    def settled(self) -> bool:
        """Nothing more will happen to this job: no poll, no collection."""
        if not self.status.terminal:
            return False
        if self.status is Status.COMPLETED:
            return self.collected or self.collection_error is not None
        return True
