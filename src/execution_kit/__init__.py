"""Run published scientific applications, and keep one exact record of each job.

Four verbs — submit, poll, fetch, cancel — on a `Backend`; HAPS is the
transport (`HapsBackend`), `FakeBackend` stands in for it in tests. Every job
is a `JobRecord` in a `JobStore`, and `collect` brings every finished job's
outputs home before its buffers expire.
"""

from .backend import (
    Backend,
    ExecutionError,
    InputRefused,
    Inputs,
    NotAvailable,
    OutputsLost,
    SignatureError,
)
from .collect import Collector, advance, collect
from .fake import FakeBackend
from .haps import HapsBackend, Target
from .model import Application, JobRecord, Status
from .store import JobStore

__all__ = [
    "Application",
    "Backend",
    "Collector",
    "ExecutionError",
    "FakeBackend",
    "HapsBackend",
    "InputRefused",
    "Inputs",
    "JobRecord",
    "JobStore",
    "NotAvailable",
    "OutputsLost",
    "SignatureError",
    "Status",
    "Target",
    "advance",
    "collect",
]

