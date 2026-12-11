"""The four verbs, and what every transport shares in implementing them.

`Architecture.md` §2 of the platform committed to these four verbs so that the
transport could be replaced without anything above it moving. A `Backend` is
one transport on one execution target; everything that is not the transport —
checking a job against the signature, packing its inputs, recording digests,
unpacking its outputs — lives here, once, so two transports cannot disagree on
what a job is.
"""

from __future__ import annotations

import fnmatch
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import archive
from .model import Application, JobRecord, is_archive, now


class ExecutionError(RuntimeError):
    """Something a caller can act on: the message says what and why."""


class SignatureError(ExecutionError):
    """The job does not match the application's signature."""


class InputRefused(ExecutionError):
    """A file the application declares it does not accept."""


class NotAvailable(ExecutionError):
    """The application is not published on this target, or nothing serves it."""


class OutputsLost(ExecutionError):
    """The job finished, and its outputs can no longer be read: expired, deleted,
    or unreadable. Final — trying again will not bring them back."""


#: What a job's inputs are: per input name, member name -> file on disk.
Inputs = Mapping[str, Mapping[str, Path]]


@runtime_checkable
class Backend(Protocol):
    """One transport on one execution target."""

    #: The transport ("haps", "fake").
    kind: str
    #: The execution target's name, as the user declared it.
    target: str

    def applications(self) -> list[Application]: ...

    def application(self, name: str, mime_type: str | None = None) -> Application: ...

    def submit(
        self,
        app: Application,
        arguments: Mapping[str, str],
        inputs: Inputs,
        *,
        tags: list[str] | None = None,
        output_reserve_mb: int | None = None,
    ) -> JobRecord: ...

    def poll(self, record: JobRecord) -> JobRecord: ...

    def fetch(self, record: JobRecord, into: Path) -> JobRecord: ...

    def cancel(self, record: JobRecord) -> None: ...


def new_handle() -> str:
    return f"job-{now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"


def argv(app: Application, arguments: Mapping[str, str]) -> list[str]:
    """The arguments in the application's order, from the job's names.

    The server checks how many arguments a job has and never their order, so
    `[timeout, name]` instead of `[name, timeout]` would run with the wrong
    values and no error. Names are required, and only names the application
    declares are accepted.
    """
    given, declared = set(arguments), set(app.arguments)
    missing, unknown = sorted(declared - given), sorted(given - declared)
    if missing or unknown:
        parts = []
        if missing:
            parts.append(f"missing {missing}")
        if unknown:
            parts.append(f"unknown {unknown}")
        raise SignatureError(
            f"{app.ref} takes arguments {app.arguments}: " + ", ".join(parts))
    return [str(arguments[name]) for name in app.arguments]


def check_inputs(app: Application, arguments: Mapping[str, str], inputs: Inputs) -> None:
    """Every declared input given, nothing else, and each one acceptable."""
    given, declared = set(inputs), set(app.inputs)
    if given != declared:
        raise SignatureError(
            f"{app.ref} takes inputs {app.inputs}, got {sorted(given)}")
    for name in app.inputs:
        files = inputs[name]
        if not is_archive(name) and len(files) != 1:
            raise SignatureError(
                f"input {name!r} of {app.ref} is one file, not an archive: "
                f"give exactly one, got {len(files)}")
        for member, path in files.items():
            archive.safe_name(member)
            if not Path(path).is_file():
                raise SignatureError(f"input {name!r}: {path} is not a file")
        patterns = [p.format(**arguments) for p in app.accepts.get(name, [])]
        if patterns:
            refused = sorted(m for m in files
                             if not any(fnmatch.fnmatchcase(m, p) for p in patterns))
            if refused:
                raise InputRefused(
                    f"{app.ref} does not accept {refused} in {name!r}; "
                    f"it accepts {patterns}")


def buffer_bytes(name: str, files: Mapping[str, Path]) -> bytes:
    if is_archive(name):
        return archive.pack({m: Path(p) for m, p in files.items()})
    (path,) = files.values()
    return Path(path).read_bytes()


def file_digests(files: Mapping[str, Path]) -> dict[str, str]:
    return {m: archive.file_digest(Path(p)) for m, p in sorted(files.items())}


def write_output(name: str, source: bytes | Path, into: Path) -> dict[str, str]:
    """An output buffer's content, written under *into*: member name -> digest."""
    if is_archive(name):
        return archive.unpack(source, into)
    return archive.write_single(source, into, name)
