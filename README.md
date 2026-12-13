# execution-kit

Run published scientific applications, and keep one exact record of every job.

A maintainer publishes an application on a HAPS: its command is fixed, image
digest included, and a job may only fill its signature — named arguments and
input files. No code travels. Where the job runs is whichever runtime serves the
application: a runtime on your own machine makes the calculation local, one on
a cluster makes it remote, and nothing in the calling code changes.

This library is the client side of that, for any program that runs jobs on
someone's behalf — an agent platform, a pack used on its own, a script.

```python
from pathlib import Path
from execution_kit import HapsBackend, JobStore, Target, collect

target = Target(name="cluster", ebservice_url="https://…/api/v1",
                ebuffer_url="https://…/api/v1", api_key="…")
backend = HapsBackend(target)
store = JobStore("~/jobs")

bigdft = backend.application("bigdft", "application/x-bigdft")
record = backend.submit(
    bigdft,
    {"name": "h2", "timeout": "600"},                   # by name, in any order
    {"inputs.tar.gz": {"h2.yaml": Path("run/h2.yaml")}},
)
store.save(record)

# On a timer, wherever jobs are run: polls, and writes every finished job's
# outputs into its destination before the buffers expire.
collect(store, lambda r: backend, lambda r: Path("run"))
```

## The four verbs

`submit`, `poll`, `fetch`, `cancel` on a `Backend`. `HapsBackend` is the
transport; `FakeBackend` runs Python functions in place of published
applications, for the tests of whatever consumes this library.

## The record

A `JobRecord` holds what provenance and a capsule need, all of it measured:

- the application as it was at submission, **its command included**: a
  record still says what ran after the application is republished;
- the arguments by name, and `argv`, what was actually sent, in order;
- the digest of every input file, and of each input buffer as sent;
- the status, verbatim from the transport as well as mapped onto five states;
- the results, and what the runtime reported (elapsed time, command…);
- after collection, where the outputs were written and the digest of every
  output file.

A `JobStore` keeps one JSON file per job. It is the only place these facts
live: read them there, never from a transport's files or from what a tool told
a model.

## Agent tools

`execution_kit.tools` gives an agent the four verbs as native tools —
`run_applications`, `run_submit`, `run_result`, `run_cancel` — for any host
that binds the agent's working directory as `_root` (agent-slapsci does). A
pack names them like any other tool:

```yaml
native:
  - module: execution_kit.tools
    functions: [run_applications, run_submit, run_result, run_cancel]
```

There is no target argument and no credential in any call: where a job runs
is the user's choice, and a **resolver** turns the agent's working directory
into a target, a key and a job registry.

- **On your own machine**, with no resolver installed, the tools read
  `~/.config/execution-kit/` (or `$EXECUTION_KIT_HOME`): `targets.json`
  declares the targets and the default one, `keys/<target>` holds each key,
  `jobs/` is the registry.
- **A platform** serving several users installs its own with
  `execution_kit.set_resolver(fn)`, where `fn(root) -> Context`: the user
  comes from `root`, and their target and key from the platform's stores. The
  key stays in the host process; the tools never return it.

```json
{"default": "laptop",
 "targets": {"laptop": {"ebservice_url": "https://…/api/v1",
                        "ebuffer_url": "https://…/api/v1",
                        "publisher": "maintainer@example.org"}}}
```

The resolver lives in `execution_kit.context`, imported by name, so a copy of
`tools.py` loaded by path (agent-slapsci's `file:` spelling builds a fresh
module object per entry) still sees the one the host installed. Outputs come
back into the directory the inputs were sent from; `run_result` collects them
when asked, and a host running a `Collector` collects them anyway.

## Decisions worth knowing

- **Arguments by name.** The HAPS server checks how many arguments a job has,
  never their order: `[timeout, name]` instead of `[name, timeout]` runs with
  the wrong values and no error. The library holds the order, once.
- **Collection does not wait to be asked.** A buffer is destroyed after its
  lifespan (an hour on the servers known), read or not. `collect` brings
  outputs home on a timer; outputs that expired first are recorded as lost,
  never as collected.
- **Outputs are streamed to disk**, never held whole in memory. Where they go
  is a parameter: a workspace today, a mount point tomorrow.
- **An input or output whose name ends in `.tar.gz`** is an archive of
  several files; any other name is one file, carried as is.
- **Accepted inputs are declared**, as `fnmatch` patterns per input
  (`Application.accepts`, `{argument}` substituted), and checked before
  anything is sent. The runtime remains the authority and checks again.
- **Unpacking refuses** absolute names, `..`, links and devices: an archive
  from the other side of a network is data, and data does not choose where it
  is written.

## Known limits

- **A buffer's lifespan bounds the whole job, queue time included.** Input
  buffers are created at submission, and the service destroys every buffer
  after its lifespan (at most 3600 s on the servers known). A job that waits
  in a queue longer than that finds its inputs gone and fails. Measured on the
  devstack: with a 3 s lifespan the runtime could not read the inputs and the
  job failed. Fine for a runtime that starts jobs at once; not yet for a
  cluster queue measured in hours.
- **Outputs are reserved before anyone knows their size.** Each output buffer
  reserves `output_reserve_mb` (1024 by default) at submission; a server may
  cap a buffer lower (500 MB on one known server). And live buffers count
  against the account: on a shared test server, an account holding seven
  output buffers of 256 MB had every further write refused (HTTP 409,
  `BackendWriteError`) until they expired. So buffers are deleted as soon as
  nothing will read them — inputs when the job ends, outputs once collected,
  or at once if the job did not complete — and the reserve is best set close
  to what the application actually writes.

## Development

```bash
uv sync --python 3.12 --extra devstack
uv run python -m pytest -q          # the devstack tests run when its extra is installed
uv run execution-kit-devstack       # a HAPS on this machine, with an `echo` application
```

The devstack is ebservice and ebuffer with password-file authentication, plus
a runtime serving `echo`, an application that runs no scientific code: it
copies its inputs and writes its arguments, which is enough to check that a
job arrived whole and came back whole.

## Licence

MIT.
