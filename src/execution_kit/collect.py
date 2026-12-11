"""Collection: bringing every finished job's outputs home, without being asked.

An output buffer is destroyed after its lifespan — one hour on the servers
known — whether or not anyone read it. So collection cannot wait for an agent
to think of it, nor for a user to come back: whoever runs jobs runs `collect`
on a timer, and every completed job is written to its destination within the
lifespan.

Where outputs go is a parameter. Today the platform passes a directory of the
user's workspace; later it will be a mount point. Nothing here assumes either.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from .backend import Backend, ExecutionError, OutputsLost
from .model import JobRecord, Status
from .store import JobStore

log = logging.getLogger(__name__)

#: The backend serving a record's target, or None if that target is gone.
BackendFor = Callable[[JobRecord], "Backend | None"]
#: Where a record's outputs are written.
DestinationFor = Callable[[JobRecord], Path]


def advance(record: JobRecord, backend: Backend, destination: Path) -> JobRecord:
    """Poll a job and, if it completed, fetch its outputs. Never raises a
    transport error: it is recorded instead, and the next round tries again."""
    try:
        if not record.status.terminal:
            record = backend.poll(record)
        if record.status is Status.COMPLETED and not record.collected:
            record = backend.fetch(record, destination)
            log.info("%s: collected into %s", record.handle, destination)
    except OutputsLost as exc:
        # Final: there is nothing left to read. Said in the record, so the job
        # does not look collected and is not polled for ever.
        log.error("%s: %s", record.handle, exc)
        record = record.model_copy(update={"collection_error": str(exc)})
    except ExecutionError as exc:
        log.warning("%s: %s (will retry)", record.handle, exc)
    return record


def collect(store: JobStore, backend_for: BackendFor,
            destination_for: DestinationFor) -> list[JobRecord]:
    """One round over every unsettled job of *store*; returns those that changed."""
    changed = []
    for record in store.unsettled():
        backend = backend_for(record)
        if backend is None:
            continue
        updated = advance(record, backend, destination_for(record))
        if updated != record:
            store.save(updated)
            changed.append(updated)
    return changed


class Collector(threading.Thread):
    """`collect` every *interval* seconds until stopped.

    *stores* is called each round, so stores created after the collector
    started — a new user's — are collected too.
    """

    def __init__(self, stores: Callable[[], list[JobStore]], backend_for: BackendFor,
                 destination_for: DestinationFor, interval: float = 10.0) -> None:
        super().__init__(name="execution-kit-collector", daemon=True)
        self.stores = stores
        self.backend_for = backend_for
        self.destination_for = destination_for
        self.interval = interval
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            for store in self.stores():
                try:
                    collect(store, self.backend_for, self.destination_for)
                except Exception:                      # one bad store must not stop the rest
                    log.exception("collection round failed for %s", store.root)
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        self._stop_event.set()
