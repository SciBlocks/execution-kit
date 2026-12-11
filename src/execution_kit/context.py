"""Where the agent tools (`execution_kit.tools`) get their target, key and registry.

The tools are the same wherever an agent runs; what changes is who answers
three questions for a given agent working directory:

- which backend serves a target — the target the USER chose, with their key;
- which registry holds this agent's jobs;
- where the collector may write outputs.

A **resolver** answers them: a function from the agent's working directory
(`_root`, bound by the host, never chosen by a model) to a `Context`. The host
installs one with `set_resolver`. Without one, `LocalResolver` serves a single
user on their own machine, from files under `EXECUTION_KIT_HOME`
(default `~/.config/execution-kit`):

    targets.json     {"default": "laptop",
                      "targets": {"laptop": {"ebservice_url": "...",
                                             "ebuffer_url": "...",
                                             "publisher": "...", "instance": ""}}}
    keys/<target>    the API key of that target, alone in the file (chmod 600) —
                     or its password, when the target declares a `username`
    jobs/            the job registry

**The resolver lives in this module, not in `tools`.** agent-slapsci loads a
`file:` entry as a fresh module object each time, so state kept in `tools`
would be invisible to a copy loaded by path. This module is always imported by
name, so there is one resolver per process, whatever spelling a pack uses.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from .backend import Backend
from .collect import advance
from .haps import HapsBackend, Target
from .model import JobRecord
from .store import JobStore

log = logging.getLogger(__name__)

BackendFor = Callable[[str | None], Backend | None]


class ContextRefused(Exception):
    """The agent cannot use the tools from where it stands; the message says why."""


@dataclass(frozen=True)
class Context:
    """What the tools need for one agent.

    Attributes:
        store: the registry of this agent's jobs (one per user, not per agent).
        backend_for: the backend serving a target name, None meaning the user's
            default; returns None when that target is missing or has no key.
        unavailable: what to tell the agent when `backend_for` returned None —
            phrased for the place where the user fixes it.
        may_write: whether the collector may write outputs at a path. Checked
            at submission and again before every collection, so an edited
            record cannot choose where outputs land.
        tags: added to every job submitted from this context.
    """

    store: JobStore
    backend_for: BackendFor
    unavailable: Callable[[], str]
    may_write: Callable[[Path], bool] = lambda path: True
    tags: tuple[str, ...] = field(default_factory=tuple)


Resolver = Callable[[Path], Context]


# ── the backend cache, shared by every resolver ─────────────────────────────

BackendFactory = Callable[[Target], Backend]
_factory: BackendFactory = HapsBackend
_backends: dict[tuple[str, str], Backend] = {}
_backends_lock = threading.Lock()


def set_backend_factory(factory: BackendFactory | None) -> None:
    """Build backends with *factory* (tests pass one returning a FakeBackend)."""
    global _factory
    _factory = factory or HapsBackend
    with _backends_lock:
        _backends.clear()


def _fingerprint(target: Target) -> str:
    """Changes whenever the target or its credential does, so an edited target
    or a new key gets a new client without anybody invalidating one."""
    secret = target.api_key or target.password
    raw = target.model_dump_json(exclude={"api_key", "password"})
    raw += hashlib.sha256((secret.get_secret_value() if secret else "").encode()).hexdigest()
    return hashlib.sha256(raw.encode()).hexdigest()


def backend_for_target(owner: str, target: Target | None) -> Backend | None:
    """The backend for *target*, built once and reused while it is unchanged.

    *owner* separates two users' targets of the same name.
    """
    if target is None:
        return None
    key = (owner, target.name)
    fingerprint = _fingerprint(target)
    with _backends_lock:
        cached = _backends.get(key)
        if cached is not None and getattr(cached, "_execution_kit_fingerprint", None) == fingerprint:
            return cached
        built = _factory(target)
        built._execution_kit_fingerprint = fingerprint  # type: ignore[attr-defined]
        _backends[key] = built
        return built


# ── the resolver ─────────────────────────────────────────────────────────────


def home() -> Path:
    return Path(os.environ.get("EXECUTION_KIT_HOME") or Path.home() / ".config" / "execution-kit")


class LocalResolver:
    """One user, their own machine: targets and keys in files under *root*."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else home()

    def _targets(self) -> dict:
        path = self.root / "targets.json"
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def target(self, name: str | None) -> Target | None:
        data = self._targets()
        chosen = name or data.get("default")
        if not isinstance(chosen, str) or not chosen:
            return None
        declared = (data.get("targets") or {}).get(chosen)
        if not isinstance(declared, dict):
            return None
        try:
            key = (self.root / "keys" / chosen).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not key:
            return None
        try:
            # A `username` makes the file a password (a development server's
            # passfile login); otherwise it holds the API key.
            secret = {"password": key} if declared.get("username") else {"api_key": key}
            return Target.model_validate({**declared, "name": chosen, **secret})
        except ValidationError as exc:
            raise ContextRefused(f"target {chosen!r} in {self.root}/targets.json is invalid: "
                                 f"{exc.errors()[0]['msg']} ({exc.errors()[0]['loc']})") from None

    def unavailable(self) -> str:
        data = self._targets()
        where = self.root
        if not data.get("targets"):
            return (f"[NO TARGET] no execution target is declared, so nothing can run. Ask the "
                    f"user to declare one in {where}/targets.json: a HAPS server, and their "
                    f"API key in {where}/keys/<target>.")
        default = data.get("default")
        if not default or default not in data["targets"]:
            return (f"[NO TARGET] targets are declared in {where}/targets.json but none is the "
                    "default. Ask the user to set `default`.")
        return (f"[NO KEY] the default target {default!r} has no API key. Ask the user to "
                f"write it in {where}/keys/{default}.")

    def __call__(self, root: Path) -> Context:
        return Context(
            store=JobStore(self.root / "jobs"),
            backend_for=lambda name: backend_for_target("", self.target(name)),
            unavailable=self.unavailable,
        )


_resolver: Resolver | None = None


def set_resolver(resolver: Resolver | None) -> None:
    """Install the host's resolver; None restores the local, single-user one."""
    global _resolver
    _resolver = resolver


def resolve(root: Path) -> Context:
    """The context of the agent working in *root*; raises ContextRefused."""
    return (_resolver or LocalResolver())(root)


# ── advancing a job: one writer at a time ───────────────────────────────────

_job_locks: dict[str, threading.Lock] = {}
_job_locks_lock = threading.Lock()


def _lock(store: JobStore, handle: str) -> threading.Lock:
    key = f"{store.root.resolve()}::{handle}"
    with _job_locks_lock:
        return _job_locks.setdefault(key, threading.Lock())


def advance_job(context: Context, record: JobRecord) -> JobRecord:
    """Poll a job and collect it if it finished; saved, and returned.

    The one place a job moves forward: a background collector and an agent's
    `run_result` may both reach the same job, and two writers of one record
    lose one write — so both go through here, under one lock per job.
    """
    with _lock(context.store, record.handle):
        current = context.store.get(record.handle) or record
        if current.settled:
            return current
        try:
            backend = context.backend_for(current.target)
        except ContextRefused:
            return current                    # its target is broken: nothing to poll with
        if backend is None:
            return current                    # its target is gone, or has no key any more
        if not current.destination or not context.may_write(Path(current.destination)):
            # Checked at submission already: a record edited since must not
            # choose where the collector writes.
            log.error("%s: outputs may not be written into %r; not collected",
                      current.handle, current.destination)
            return current
        updated = advance(current, backend, Path(current.destination))
        if updated != current:
            context.store.save(updated)
        return updated
