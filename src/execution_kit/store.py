"""The job registry: one JSON file per job.

The one place a job's facts live. Provenance, capsules and any interface read
records from here — never a transport's own files, never what a tool told a
model. One file per job rather than one shared file, so two processes writing
two jobs never rewrite each other's, and a corrupt file costs one job.

Where the store lives is the caller's choice (one per user, on the platform).
"""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

from pydantic import ValidationError

from .model import JobRecord

log = logging.getLogger(__name__)


class JobStore:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def path(self, handle: str) -> Path:
        if not handle or "/" in handle or handle.startswith("."):
            raise ValueError(f"not a job handle: {handle!r}")
        return self.root / f"{handle}.json"

    def save(self, record: JobRecord) -> JobRecord:
        """Write atomically: a reader sees the old record or the new, never half."""
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(record.model_dump_json(indent=2))
            os.replace(tmp, self.path(record.handle))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return record

    def get(self, handle: str) -> JobRecord | None:
        path = self.path(handle)
        if not path.is_file():
            return None
        return JobRecord.model_validate_json(path.read_text(encoding="utf-8"))

    def __iter__(self) -> Iterator[JobRecord]:
        if not self.root.is_dir():
            return
        for path in sorted(self.root.glob("job-*.json")):
            try:
                yield JobRecord.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValidationError) as exc:
                log.warning("unreadable job record %s: %s", path, exc)

    def handles(self) -> set[str]:
        return {record.handle for record in self}

    def unsettled(self) -> list[JobRecord]:
        """Jobs something may still happen to: to poll, or to collect."""
        return [record for record in self if not record.settled]
