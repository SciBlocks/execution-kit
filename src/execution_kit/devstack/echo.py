"""The `echo` runtime: a HAPS application that runs no scientific code.

    python -m execution_kit.devstack.echo --ebservice URL --ebuffer URL --workdir DIR

It copies its input files into its outputs and writes its arguments to
`args.txt` — enough for a test to check that a job arrived whole, ran with the
right arguments in the right order, and came back whole. Its signature has two
arguments so that an inversion would show.

Started by the devstack; publishes `echo` and serves it until stopped.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import signal
import sys
import time
from pathlib import Path

from haps_client import HapsClient as PublisherClient
from haps_runtime import HapsClient
from haps_runtime_executor import RuntimeJob, RuntimeJobError, RuntimeService

from .. import archive

log = logging.getLogger("execution_kit.devstack.echo")

NAME = "echo"
MIME_TYPE = "application/x-execution-kit-echo"
REQUEST = {
    "name": NAME,
    "mime_type": MIME_TYPE,
    "code": "execution-kit echo: copy the inputs, write the arguments to args.txt",
    "argument_names": ["text", "delay_s"],
    "result_names": ["exit_code", "files"],
    "ebin_names": ["inputs.tar.gz"],
    "ebout_names": ["outputs.tar.gz"],
    "runtime_uuid": "",
    "policy_uid": "",
    "tags": ["stage::test", "via::execution-kit-devstack"],
}


class EchoJob(RuntimeJob):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.args: dict[str, str] = {}
        self.rundir = Path(self.config["workdir"]) / self.job_uuid
        self.given = self.rundir / "inputs"
        self.made = self.rundir / "outputs"
        self.count = 0

    def vinput(self, index: int, name: str, value: str) -> None:
        self.args[name] = value

    def ebinput(self, index: int, name: str, buffer_uuid: str) -> None:
        data = self.client.buffers.get(buffer_uuid).fetch()
        try:
            self.count = len(archive.unpack(data, self.given))
        except archive.ArchiveError as exc:
            raise RuntimeJobError(f"input {name}: {exc}") from exc

    def execute(self) -> None:
        self.made.mkdir(parents=True, exist_ok=True)
        # A delay, so that a test can catch a job running and cancel it.
        deadline = time.monotonic() + float(self.args.get("delay_s") or 0)
        while time.monotonic() < deadline:
            if self.wait(0.2):
                return
        for path in sorted(self.given.rglob("*")):
            if path.is_file():
                dest = self.made / "copy" / path.relative_to(self.given)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
        (self.made / "args.txt").write_text(f"{self.args.get('text', '')} "
                                            f"{self.args.get('delay_s', '')}")
        self.set_runtime_metadata({"command": "echo", "elapsed_s": 0})

    def voutput(self, index: int, name: str) -> str:
        return {"exit_code": "0", "files": str(self.count)}.get(name, "")

    def eboutput(self, index: int, name: str, buffer_uuid: str) -> None:
        files = {p.relative_to(self.made).as_posix(): p
                 for p in sorted(self.made.rglob("*")) if p.is_file()}
        self.client.buffers.get(buffer_uuid).fill(archive.pack(files))

    def cleanup(self) -> None:
        shutil.rmtree(self.rundir, ignore_errors=True)


def ensure_runtime(client: HapsClient):
    for runtime in client.runtimes.find(accepted_mime_type=MIME_TYPE):
        if runtime.state is not None and runtime.state >= 0:
            return runtime
        runtime.delete()
    runtime = client.runtimes.create({"name": "echo-runtime", "accepted_mime_type": MIME_TYPE,
                                      "tags": ["via::execution-kit-devstack"]}, blocking=True)
    if runtime.state is None or runtime.state < 0:
        raise RuntimeError(f"the server put the echo runtime in error: {runtime.state_desc}")
    return runtime


def ensure_application(publisher: PublisherClient) -> None:
    for published in publisher.mservices.find(mime_type=MIME_TYPE):
        if published.state is not None and published.state >= 0 and published.name == NAME:
            return
    publisher.mservices.create(REQUEST, blocking=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ebservice", required=True)
    parser.add_argument("--ebuffer", required=True)
    parser.add_argument("--username", default="maintainer")
    parser.add_argument("--password", default="maintainer-devstack")
    parser.add_argument("--workdir", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    kwargs = {"ebservice_url": args.ebservice, "ebuffer_url": args.ebuffer,
              "username": args.username, "password": args.password}
    client = HapsClient(**kwargs)
    publisher = PublisherClient(**kwargs)
    try:
        runtime = ensure_runtime(client)
        ensure_application(publisher)
    finally:
        publisher.close()
    Path(args.workdir).mkdir(parents=True, exist_ok=True)
    service = RuntimeService(runtime, EchoJob, {"workdir": args.workdir}, polltime=0.5)
    signal.signal(signal.SIGTERM, lambda *_: service.stop())
    signal.signal(signal.SIGINT, lambda *_: service.stop())
    log.info("serving %s (%s)", NAME, MIME_TYPE)
    service.start()
    while service.is_alive():
        service.join(timeout=1)
    client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
