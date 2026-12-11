"""Run published scientific applications, and keep one exact record of each job.

Four verbs — submit, poll, fetch, cancel — on a `Backend`; HAPS is the
transport (`HapsBackend`), `FakeBackend` stands in for it in tests. Every job
is a `JobRecord` in a `JobStore`, and `collect` brings every finished job's
outputs home before its buffers expire.

`execution_kit.tools` gives an agent the same verbs as native tools
(`run_applications`, `run_submit`, `run_result`, `run_cancel`); the host decides,
through `set_resolver`, which target, key and registry they use.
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
from .context import Context, ContextRefused, LocalResolver, set_backend_factory, set_resolver
from .fake import FakeBackend
from .haps import HapsBackend, Target
from .model import Application, JobRecord, Status
from .store import JobStore

__all__ = [
    "Application",
    "Backend",
    "Collector",
    "Context",
    "ContextRefused",
    "ExecutionError",
    "FakeBackend",
    "HapsBackend",
    "InputRefused",
    "Inputs",
    "JobRecord",
    "JobStore",
    "LocalResolver",
    "NotAvailable",
    "OutputsLost",
    "SignatureError",
    "Status",
    "Target",
    "advance",
    "collect",
    "set_backend_factory",
    "set_resolver",
]

