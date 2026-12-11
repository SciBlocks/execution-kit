"""The tools an agent runs calculations with: published applications, on the user's target.

    run_applications()                                what can run, and where
    run_submit(application, arguments, directory)     -> a job handle
    run_result(handle)                                status, results, files written back
    run_cancel(handle)

A pack names them like any other native tool:

    native:
      - module: execution_kit.tools
        functions: [run_applications, run_submit, run_result, run_cancel]

**Who is asking is read from `_root`, never from an argument.** The host binds
`_root` — the agent's working directory — into every call, and a model cannot
override it. The resolver installed in `execution_kit.context` turns it into a
target, a key and a registry: a platform installs its own, and without one
the tools serve a single user from local files. The key never appears in what
a tool returns.

**There is no target argument.** Where calculations run is the user's choice;
an agent reads it with `run_applications` and cannot change it.

**No code travels.** A job fills a published signature: named arguments and
input files. The command was fixed when the application was published.
"""

from __future__ import annotations

import fnmatch
import json
import time
from pathlib import Path, PurePosixPath

from execution_kit.backend import ExecutionError
from execution_kit.context import Context, ContextRefused, advance_job, resolve
from execution_kit.model import JobRecord, Status, is_archive

SUPPORTS_EXPLICIT_ROOT = True

#: How long `run_result` may wait for a job before handing back.
MAX_WAIT_S = 300
POLL_S = 1.0
SHOWN_FILES = 15


class _Refused(Exception):
    """Something the agent can act on; its message is the answer."""


def _context(_root: str | Path | None) -> tuple[Context, Path]:
    if not _root:
        raise _Refused("[ERROR] this tool has no working directory bound: the host must "
                       "bind `_root`")
    root = Path(_root).resolve()
    try:
        return resolve(root), root
    except ContextRefused as exc:
        raise _Refused(f"[ERROR] {exc}") from None


def _directory(root: Path, relative: str) -> Path:
    pure = PurePosixPath(relative or ".")
    if pure.is_absolute() or ".." in pure.parts:
        raise _Refused(f"[ERROR] {relative!r}: give a directory relative to your working "
                       "directory")
    path = (root / pure).resolve()
    if not path.is_relative_to(root):
        raise _Refused(f"[ERROR] {relative!r} leaves your working directory")
    if not path.is_dir():
        raise _Refused(f"[ERROR] {relative!r} is not a directory of your working directory")
    return path


def _shown(root: Path, path: Path | str) -> str:
    try:
        return Path(path).resolve().relative_to(root).as_posix() or "."
    except ValueError:
        return str(path)


def _parse(value, what: str):
    """A dict or list as given — or as JSON text, which models send as often."""
    if isinstance(value, str):
        try:
            return json.loads(value) if value.strip() else None
        except json.JSONDecodeError as exc:
            raise _Refused(f"[ERROR] {what} is not valid JSON: {exc}") from exc
    return value


# ── the tools ─────────────────────────────────────────────────────────────


def run_applications(_root: str = "") -> str:
    """What can run, and where: the applications published on your execution target.

    Each application is a published program with a FIXED command: you never
    send code, only its named arguments and its input files. The listing gives,
    for each: its signature (arguments, inputs, outputs, results), whether a
    runtime currently serves it, and which input files it accepts when it says.

    The target — which server, hence which machine — is the user's choice and
    not yours: if none is set, tell the user so rather than planning around it.
    """
    try:
        context, _ = _context(_root)
        backend = context.backend_for(None)
    except _Refused as exc:
        return str(exc)
    except ContextRefused as exc:
        return f"[ERROR] {exc}"
    if backend is None:
        return context.unavailable()
    try:
        apps = backend.applications()
    except ExecutionError as exc:
        return f"[ERROR] target {backend.target!r}: {exc}"
    lines = [f"execution target: {backend.target}"]
    if not apps:
        lines.append("  no application is published there for you.")
    for app in sorted(apps, key=lambda a: a.name):
        state = "served" if app.served else "NOT SERVED — no runtime: a job would wait"
        lines.append(f"- {app.name}  ({app.mime_type})  {state}")
        lines.append(f"    arguments {app.arguments}   inputs {app.inputs}   "
                     f"outputs {app.outputs}   results {app.results}")
        for name, patterns in app.accepts.items():
            lines.append(f"    {name} accepts {patterns}")
        if app.description:
            lines.append(f"    {app.description}")
    return "\n".join(lines)


def run_submit(application: str, arguments: dict, directory: str = ".",
               files: list | None = None, mime_type: str = "", _root: str = "") -> str:
    """Run a published application on the user's execution target.

    Sends the input files from DIRECTORY and the named arguments; nothing else
    travels. Returns at once with a job handle: the outputs are written back
    into DIRECTORY when the job finishes, whether or not you ask. Call
    run_result(handle) to wait for it and read what came back.

    Args:
        application: The application's name, as run_applications lists it.
        arguments: Every argument of its signature, by name, as strings —
            e.g. {"name": "h2", "timeout": "600"}. Order does not matter.
        directory: The directory holding the input files, relative to your
            working directory. The outputs are written back into it.
        files: The input files to send, relative to DIRECTORY. Default: every
            file directly in DIRECTORY the application accepts (or every file,
            when it declares nothing).
        mime_type: Only when two applications share a name.
    """
    try:
        context, root = _context(_root)
        backend = context.backend_for(None)
        if backend is None:
            return context.unavailable()
        where = _directory(root, directory)
        if not context.may_write(where):
            raise _Refused(f"[ERROR] outputs may not be written into {_shown(root, where)}")
        args = _parse(arguments, "arguments") or {}
        if not isinstance(args, dict):
            raise _Refused("[ERROR] arguments must be an object mapping each argument's "
                           "name to its value")
        app = backend.application(application, mime_type or None)
        if len(app.inputs) != 1:
            raise _Refused(f"[ERROR] {app.ref} takes {len(app.inputs)} inputs "
                           f"{app.inputs}; run_submit sends one input today")
        (input_name,) = app.inputs
        names = _parse(files, "files")
        if names is None:
            candidates = sorted(p.name for p in where.iterdir()
                                if p.is_file() and not p.name.startswith("."))
            patterns = [p.format(**{k: str(v) for k, v in args.items()})
                        for p in app.accepts.get(input_name, [])]
            if patterns:
                candidates = [n for n in candidates
                              if any(fnmatch.fnmatchcase(n, p) for p in patterns)]
            names = candidates
        if not names:
            raise _Refused(f"[ERROR] no input file to send from {_shown(root, where)}")
        if not is_archive(input_name) and len(names) != 1:
            raise _Refused(f"[ERROR] input {input_name!r} is one file: name exactly one in "
                           f"`files`, not {len(names)}")
        selected = {}
        for name in names:
            path = (where / str(name)).resolve()
            if not path.is_relative_to(where) or not path.is_file():
                raise _Refused(f"[ERROR] {name!r} is not a file of {_shown(root, where)}")
            member = path.relative_to(where).as_posix() if is_archive(input_name) else input_name
            selected[member] = path
        record = backend.submit(app, {k: str(v) for k, v in args.items()},
                                {input_name: selected}, tags=list(context.tags))
        # Where the collector writes the outputs: decided now, by the host.
        record = record.model_copy(update={"destination": str(where)})
        context.store.save(record)
    except _Refused as exc:
        return str(exc)
    except (ExecutionError, ContextRefused) as exc:
        return f"[ERROR] {exc}"
    return (f"[SUBMITTED] {record.handle}: {app.ref} on target {record.target}, "
            f"arguments {record.argv}, {len(selected)} file(s) sent from "
            f"{_shown(root, where)}. The outputs will be written back there. "
            f"Call run_result({record.handle!r}) to wait for it.")


def _report(root: Path, record: JobRecord) -> str:
    head = f"{record.handle}: {record.application.ref} on target {record.target}"
    if not record.status.terminal:
        return (f"[{record.status.value.upper()}] {head} — still "
                f"{record.transport_status or record.status.value}. Call run_result again.")
    if record.status is Status.CANCELLED:
        return f"[CANCELLED] {head}. {record.transport_detail}".rstrip()
    if record.status is Status.FAILED:
        return (f"[FAILED] {head}: the HAPS could not run it — "
                f"{record.transport_detail or 'no detail'}. This is not the application's "
                "verdict on your inputs: it never produced one.")
    if record.collection_error:
        return f"[OUTPUTS LOST] {head}: it completed, but {record.collection_error}"
    if not record.collected:
        return (f"[COMPLETED] {head}, but its outputs are not written back yet. "
                "Call run_result again.")
    lines = [f"[COMPLETED] {head}"]
    if record.results:
        lines.append("  results: " + ", ".join(f"{k}={v}" for k, v in record.results.items()))
    elapsed = record.runtime.get("elapsed_s")
    if elapsed is not None:
        lines.append(f"  ran for {elapsed} s")
    written = sorted({m for files in record.outputs.values() for m in files})
    dest = _shown(root, record.destination or "")
    shown = ", ".join(written[:SHOWN_FILES]) + (", …" if len(written) > SHOWN_FILES else "")
    lines.append(f"  {len(written)} file(s) written into {dest}: {shown}")
    lines.append("  A completed job means the application ran; its results say how it went.")
    return "\n".join(lines)


def run_result(handle: str, wait_s: int = 60, _root: str = "") -> str:
    """Wait for a job started by run_submit, and report what came back.

    Gives the status, the application's results (an exit code, a few values)
    and the files written back into the job's directory. If the job is still
    running when the wait ends, call run_result again.

    Args:
        handle: The handle run_submit returned.
        wait_s: How long to wait for it to finish, in seconds (at most 300).
    """
    try:
        context, root = _context(_root)
    except _Refused as exc:
        return str(exc)
    record = context.store.get(str(handle).strip())
    if record is None:
        return f"[ERROR] no job {handle!r} of yours"
    deadline = time.monotonic() + max(0, min(int(wait_s or 0), MAX_WAIT_S))
    while True:
        record = advance_job(context, record)
        if record.settled or time.monotonic() >= deadline:
            return _report(root, record)
        time.sleep(POLL_S)


def run_cancel(handle: str, _root: str = "") -> str:
    """Ask for a job started by run_submit to be stopped.

    Args:
        handle: The handle run_submit returned.
    """
    try:
        context, _ = _context(_root)
    except _Refused as exc:
        return str(exc)
    record = context.store.get(str(handle).strip())
    if record is None:
        return f"[ERROR] no job {handle!r} of yours"
    if record.status.terminal:
        return f"{record.handle} is already {record.status.value}"
    try:
        backend = context.backend_for(record.target)
        if backend is None:
            return context.unavailable()
        backend.cancel(record)
    except (ExecutionError, ContextRefused) as exc:
        return f"[ERROR] {exc}"
    return f"cancellation requested for {record.handle}; run_result tells when it has stopped."
